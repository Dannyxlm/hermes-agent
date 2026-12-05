"""Zero-data-loss cold-archive export and offline compaction for Hermes ``state.db``.

Exports archived (``archived=1``) automated sessions (by default ``cron`` and ``subagent``)
and their associated messages, usage, prompts, and terminal ledger rows into a verified,
read-only cold-archive SQLite database before compacting the live database:

1. Verifies no active writer processes hold ``state.db`` (``--offline`` required for writes).
2. Creates a verified pre-maintenance SQLite backup (``PRAGMA integrity_check == ok``).
3. Selects safe-to-export ``archived=1`` sessions (never touching ``archived=0``, active
   ``work_launches``/``worker_executions``/``session_admissions``, pending ``async_delegations``,
   or ``conversation_generations``).
4. Exports selected rows into ``--archive-out`` and verifies ``PRAGMA integrity_check == ok``
   plus exact row-count parity BEFORE deleting a single row from the source DB.
5. Deletes exported rows from source DB, prunes orphaned/expired ``gateway.admission.result.v1.*``
   and ``gateway.local_policy.v1:*`` entries from ``state_meta``, deduplicates identical
   non-empty ``reasoning``/``reasoning_content`` blobs (preserving ``reasoning_content == ""``),
   reinstalls & rebuilds FTS5 indexes (with archived-session trigram exclusion), runs
   ``VACUUM`` + ``PRAGMA wal_checkpoint(TRUNCATE)``, and verifies integrity + invariants.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, Sequence

from persistence.authority.vocabulary import RETRY_HORIZON_S
from persistence.sqlite._schema import _FTS_SESSION_TRIGRAM_TRIGGERS, _drop_fts_triggers, _is_trigram_unavailable_error
from persistence.sqlite._schema_ddl import FTS_SQL, FTS_STORAGE_VERSION, FTS_TRIGRAM_SQL, SCHEMA_VERSION
from persistence.sqlite.conversation._store.local import POLICY_PREFIX
from persistence.sqlite.conversation._store.messages_sql import REASONING_DEDUP_META_KEY, dedup_reasoning_fields
from persistence.sqlite.conversation._store.retirement import RETIRED_PREFIX
from persistence.sqlite.conversation._store.terminal import ADMISSION_PREFIX, RESULT_PREFIX
from persistence.sqlite.housekeeping._retirement import prune_expired_state_meta

_SQL_CHUNK = 900
_DEFAULT_SOURCES = ("cron", "subagent")

_EXPORT_TABLES = (
    "schema_version",
    "system_prompts",
    "sessions",
    "messages",
    "session_model_usage",
    "usage_events",
    "session_activity_steps",
    "session_admissions",
    "worker_executions",
    "worker_receipts",
    "work_launches",
    "async_delegations",
    "state_meta",
)


def _chunks(items: Sequence[str], size: int = _SQL_CHUNK) -> Iterable[list[str]]:
    seq = list(items)
    for start in range(0, len(seq), size):
        yield seq[start : start + size]


def _placeholders(n: int) -> str:
    return ",".join("?" for _ in range(n))


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


def _table_columns(conn: sqlite3.Connection, name: str) -> list[str]:
    return [row[1] for row in conn.execute(f'PRAGMA table_info("{name}")').fetchall()]


def find_open_db_holders(db_path: Path) -> list[tuple[int, str]]:
    """Return ``[(pid, fd_target), ...]`` for other processes holding *db_path* or its WAL/SHM."""
    resolved = db_path.resolve()
    targets = {
        str(resolved),
        f"{resolved}-wal",
        f"{resolved}-shm",
        f"{resolved}-journal",
    }
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return []
    me = os.getpid()
    holders: list[tuple[int, str]] = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == me:
            continue
        fd_dir = entry / "fd"
        try:
            for fd in fd_dir.iterdir():
                try:
                    link = os.readlink(fd)
                except OSError:
                    continue
                if link in targets:
                    holders.append((pid, link))
        except OSError:
            continue
    return holders


def verify_no_active_writers(db_path: Path) -> None:
    """Fail closed if any other process holds *db_path* open or holds a SQLite lock."""
    holders = find_open_db_holders(db_path)
    if holders:
        desc = ", ".join(f"pid={pid} ({path})" for pid, path in holders[:5])
        raise RuntimeError(
            f"Refusing offline compaction while active process(es) hold {db_path}: {desc}"
        )
    conn = sqlite3.connect(str(db_path), timeout=1.0, isolation_level=None)
    try:
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError as exc:
        raise RuntimeError(f"Could not acquire exclusive lock on {db_path}: {exc}") from exc
    finally:
        conn.close()


def create_verified_backup(db_path: Path, backup_path: Path, *, overwrite: bool = False) -> Path:
    """Create a full WAL-safe SQLite backup of *db_path* and verify ``PRAGMA integrity_check == ok``."""
    if backup_path.exists() and not overwrite:
        raise FileExistsError(f"Backup path already exists: {backup_path}")
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".cold-backup-", suffix=".sqlite3", dir=str(backup_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        src = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=10.0)
        try:
            src.execute("PRAGMA query_only = 1")
            src.execute("BEGIN")
            src.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
            dst = sqlite3.connect(str(tmp_path), timeout=10.0)
            try:
                src.backup(dst)
                dst.commit()
            finally:
                dst.close()
            src.execute("ROLLBACK")
        finally:
            src.close()

        chk = sqlite3.connect(f"{tmp_path.resolve().as_uri()}?mode=ro", uri=True, timeout=10.0)
        try:
            res = chk.execute("PRAGMA integrity_check").fetchall()
            if res != [("ok",)]:
                raise RuntimeError(f"Pre-maintenance backup failed integrity_check: {res}")
        finally:
            chk.close()

        if backup_path.exists() and overwrite:
            with contextlib.suppress(OSError):
                os.chmod(backup_path, 0o600)
        os.replace(tmp_path, backup_path)
        os.chmod(backup_path, 0o400)
        return backup_path
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def select_exportable_sessions(
    conn: sqlite3.Connection,
    sources: Sequence[str] = _DEFAULT_SOURCES,
    *,
    include_other_older_than_days: float | None = None,
) -> list[str]:
    """Select ``archived=1`` sessions in *sources* (plus optionally other ``archived=1`` sessions
    older than *include_other_older_than_days* days) that are safe to move to cold archive.

    Excludes any session that:
    - has a retained (``archived=0`` or non-candidate) child or ancestor in its parent chain,
    - has unresolved (non-terminal) ``session_admissions`` or ``worker_executions``,
    - has unfinished ``work_launches`` (``finished_at IS NULL``), or
    - has pending ``async_delegations``.
    """
    clean_sources = tuple(dict.fromkeys(s.strip() for s in sources if s.strip()))
    if not clean_sources and include_other_older_than_days is None:
        return []
    where_parts: list[str] = ["COALESCE(archived, 0) <> 0"]
    params: list[Any] = []
    if include_other_older_than_days is None:
        marks = _placeholders(len(clean_sources))
        where_parts.append(f"source IN ({marks})")
        params.extend(clean_sources)
    else:
        cutoff = time.time() - max(0.0, float(include_other_older_than_days)) * 86400.0
        if clean_sources:
            marks = _placeholders(len(clean_sources))
            where_parts.append(f"(source IN ({marks}) OR COALESCE(ended_at, started_at, 0) < ?)")
            params.extend(clean_sources)
            params.append(cutoff)
        else:
            where_parts.append("COALESCE(ended_at, started_at, 0) < ?")
            params.append(cutoff)
    candidates = {
        row[0]
        for row in conn.execute(
            f"SELECT id FROM sessions WHERE {' AND '.join(where_parts)}",
            params,
        ).fetchall()
    }
    if not candidates:
        return []

    # Exclude any session with non-terminal admissions/workers or unfinished launches/delegations.
    blocked: set[str] = set()
    if _table_exists(conn, "session_admissions"):
        blocked.update(
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT target_session_id FROM session_admissions WHERE status != 'terminal'"
            ).fetchall()
        )
    if _table_exists(conn, "worker_executions"):
        blocked.update(
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT session_id FROM worker_executions WHERE status != 'terminal'"
            ).fetchall()
        )
    if _table_exists(conn, "work_launches"):
        for launcher_sid, child_sid in conn.execute(
            "SELECT launcher_session_id, child_session_id FROM work_launches WHERE finished_at IS NULL"
        ).fetchall():
            if launcher_sid:
                blocked.add(launcher_sid)
            if child_sid:
                blocked.add(child_sid)
    if _table_exists(conn, "async_delegations"):
        for orig_s, parent_sid, orig_sid in conn.execute(
            "SELECT origin_session, parent_session_id, origin_session_id "
            "FROM async_delegations WHERE delivery_state = 'pending'"
        ).fetchall():
            for sid in (orig_s, parent_sid, orig_sid):
                if sid:
                    blocked.add(sid)

    # Propagate blocks upward along parent_session_id among candidates, protecting ancestors
    # of any retained (archived=0 or non-candidate archived=1) or blocked session.
    parent_map = {
        row[0]: row[1]
        for row in conn.execute(
            "SELECT id, parent_session_id FROM sessions WHERE parent_session_id IS NOT NULL"
        ).fetchall()
    }
    retained_children = {
        parent_id
        for child_id, parent_id in parent_map.items()
        if child_id not in candidates
    }
    blocked.update(retained_children)
    frontier = list(blocked)
    while frontier:
        cur = frontier.pop()
        p = parent_map.get(cur)
        if p and p in candidates and p not in blocked:
            blocked.add(p)
            frontier.append(p)

    return sorted(candidates - blocked)


def _strip_table_fk_constraints(create_sql: str) -> str:
    """Create cold-archive tables cleanly without strict cross-row FK/trigger coupling."""
    # Keep column types and primary keys verbatim; remove FOREIGN KEY / REFERENCES clauses so
    # exported rows remain self-contained even if a parent session stays in the live DB.
    import re
    fk_action = r"(?:\s+ON\s+(?:DELETE|UPDATE)\s+(?:CASCADE|RESTRICT|SET\s+NULL|NO\s+ACTION))*"
    cleaned = re.sub(
        rf",\s*FOREIGN\s+KEY\s*\([^)]+\)\s*REFERENCES\s+\w+\s*\([^)]+\){fk_action}",
        "",
        create_sql,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        rf"\s+REFERENCES\s+\w+\s*\([^)]+\){fk_action}",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    return cleaned


def _copy_rows(
    src: sqlite3.Connection,
    dst: sqlite3.Connection,
    table: str,
    where_sql: str,
    params: Sequence[Any],
) -> int:
    cols = _table_columns(src, table)
    col_list = ", ".join(f'"{c}"' for c in cols)
    marks = _placeholders(len(cols))
    rows = src.execute(f'SELECT {col_list} FROM "{table}" {where_sql}', params).fetchall()
    if rows:
        dst.executemany(f'INSERT OR IGNORE INTO "{table}" ({col_list}) VALUES ({marks})', rows)
    return len(rows)


def _export_to_cold_archive(
    src: sqlite3.Connection,
    archive_path: Path,
    export_ids: list[str],
    *,
    source_db_path: Path,
    sources: Sequence[str],
    overwrite: bool = False,
) -> dict[str, int]:
    """Write selected rows into *archive_path* and verify integrity + exact parity before return."""
    if archive_path.exists() and not overwrite:
        raise FileExistsError(f"Cold archive output already exists: {archive_path}")
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".cold-archive-", suffix=".sqlite3", dir=str(archive_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    counts: dict[str, int] = {}
    exported_admissions: list[str] = []
    exported_executions: list[str] = []

    try:
        dst = sqlite3.connect(str(tmp_path), timeout=10.0)
        try:
            dst.execute("PRAGMA journal_mode = DELETE")
            dst.execute("PRAGMA synchronous = NORMAL")
            for tbl in _EXPORT_TABLES:
                if not _table_exists(src, tbl):
                    continue
                row = src.execute(
                    "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                    (tbl,),
                ).fetchone()
                if row and row[0]:
                    dst.execute(_strip_table_fk_constraints(row[0]))

            if _table_exists(src, "schema_version"):
                _copy_rows(src, dst, "schema_version", "", ())

            export_set = set(export_ids)
            for tbl, col in (
                ("sessions", "id"),
                ("messages", "session_id"),
                ("session_model_usage", "session_id"),
                ("usage_events", "session_id"),
                ("session_activity_steps", "session_id"),
            ):
                if not _table_exists(src, tbl):
                    continue
                total = 0
                for chunk in _chunks(export_ids):
                    total += _copy_rows(
                        src, dst, tbl, f"WHERE {col} IN ({_placeholders(len(chunk))})", chunk,
                    )
                counts[tbl] = total

            # system_prompts referenced by exported sessions
            if _table_exists(src, "system_prompts"):
                prompt_hashes: set[str] = set()
                for chunk in _chunks(export_ids):
                    for (h,) in src.execute(
                        f"SELECT DISTINCT system_prompt_hash FROM sessions "
                        f"WHERE id IN ({_placeholders(len(chunk))}) AND system_prompt_hash IS NOT NULL",
                        chunk,
                    ).fetchall():
                        prompt_hashes.add(h)
                sp_total = 0
                for chunk in _chunks(sorted(prompt_hashes)):
                    sp_total += _copy_rows(
                        src, dst, "system_prompts", f"WHERE hash IN ({_placeholders(len(chunk))})", chunk,
                    )
                counts["system_prompts"] = sp_total

            # Terminal admissions, workers, receipts for exported sessions
            if _table_exists(src, "session_admissions"):
                adm_total = 0
                for chunk in _chunks(export_ids):
                    adm_ids = [
                        r[0]
                        for r in src.execute(
                            f"SELECT admission_id FROM session_admissions "
                            f"WHERE target_session_id IN ({_placeholders(len(chunk))}) AND status = 'terminal'",
                            chunk,
                        ).fetchall()
                    ]
                    exported_admissions.extend(adm_ids)
                    adm_total += _copy_rows(
                        src, dst, "session_admissions",
                        f"WHERE target_session_id IN ({_placeholders(len(chunk))}) AND status = 'terminal'",
                        chunk,
                    )
                counts["session_admissions"] = adm_total

            if _table_exists(src, "worker_executions"):
                we_total = 0
                for chunk in _chunks(export_ids):
                    exec_ids = [
                        r[0]
                        for r in src.execute(
                            f"SELECT execution_id FROM worker_executions "
                            f"WHERE session_id IN ({_placeholders(len(chunk))}) AND status = 'terminal'",
                            chunk,
                        ).fetchall()
                    ]
                    exported_executions.extend(exec_ids)
                    we_total += _copy_rows(
                        src, dst, "worker_executions",
                        f"WHERE session_id IN ({_placeholders(len(chunk))}) AND status = 'terminal'",
                        chunk,
                    )
                counts["worker_executions"] = we_total

            if _table_exists(src, "worker_receipts") and exported_executions:
                wr_total = 0
                for chunk in _chunks(exported_executions):
                    wr_total += _copy_rows(
                        src, dst, "worker_receipts",
                        f"WHERE execution_id IN ({_placeholders(len(chunk))})",
                        chunk,
                    )
                counts["worker_receipts"] = wr_total

            # Finished work_launches wholly within exported/absent sessions
            if _table_exists(src, "work_launches"):
                wl_ids: list[str] = []
                for lid, launcher_sid, child_sid in src.execute(
                    "SELECT launch_id, launcher_session_id, child_session_id "
                    "FROM work_launches WHERE finished_at IS NOT NULL"
                ).fetchall():
                    if child_sid in export_set and (
                        launcher_sid in export_set
                        or src.execute("SELECT 1 FROM sessions WHERE id = ?", (launcher_sid,)).fetchone() is None
                    ):
                        wl_ids.append(lid)
                wl_total = 0
                for chunk in _chunks(wl_ids):
                    wl_total += _copy_rows(
                        src, dst, "work_launches", f"WHERE launch_id IN ({_placeholders(len(chunk))})", chunk,
                    )
                counts["work_launches"] = wl_total

            # state_meta receipts belonging to exported sessions/admissions
            if _table_exists(src, "state_meta"):
                meta_keys: list[str] = []
                for sid in export_ids:
                    meta_keys.append(POLICY_PREFIX + sid)
                    meta_keys.append(RETIRED_PREFIX + sid)
                for aid in exported_admissions:
                    meta_keys.append(ADMISSION_PREFIX + aid)
                    meta_keys.append(RESULT_PREFIX + aid)
                sm_total = 0
                for chunk in _chunks(meta_keys):
                    sm_total += _copy_rows(
                        src, dst, "state_meta", f"WHERE key IN ({_placeholders(len(chunk))})", chunk,
                    )
                dst.executemany(
                    "INSERT OR REPLACE INTO state_meta(key, value) VALUES (?, ?)",
                    [
                        ("cold_archive_created_at", str(time.time())),
                        ("cold_archive_source_db", str(source_db_path)),
                        ("cold_archive_sources", json.dumps(list(sources))),
                        ("cold_archive_sessions", str(counts.get("sessions", 0))),
                        ("cold_archive_messages", str(counts.get("messages", 0))),
                    ],
                )
                counts["state_meta"] = sm_total

            # Create helpful lookup indexes in the cold archive
            if _table_exists(dst, "sessions"):
                dst.execute("CREATE INDEX IF NOT EXISTS idx_cold_sessions_source ON sessions(source, started_at DESC)")
            if _table_exists(dst, "messages"):
                dst.execute("CREATE INDEX IF NOT EXISTS idx_cold_messages_session_id ON messages(session_id, id)")
            dst.commit()

            # Mandatory integrity + parity verification before returning
            ic = dst.execute("PRAGMA integrity_check").fetchall()
            if ic != [("ok",)]:
                raise RuntimeError(f"Cold archive integrity_check failed: {ic}")
            for tbl, col in (
                ("sessions", "id"),
                ("messages", "session_id"),
                ("session_model_usage", "session_id"),
                ("usage_events", "session_id"),
                ("session_activity_steps", "session_id"),
            ):
                if not _table_exists(src, tbl):
                    continue
                src_count = sum(
                    src.execute(
                        f'SELECT COUNT(*) FROM "{tbl}" WHERE {col} IN ({_placeholders(len(chunk))})', chunk,
                    ).fetchone()[0]
                    for chunk in _chunks(export_ids)
                )
                dst_count = dst.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
                if src_count != dst_count:
                    raise RuntimeError(
                        f"Cold archive parity mismatch for {tbl}: source={src_count} archive={dst_count}"
                    )
        finally:
            dst.close()

        if archive_path.exists() and overwrite:
            with contextlib.suppress(OSError):
                os.chmod(archive_path, 0o600)
        os.replace(tmp_path, archive_path)
        os.chmod(archive_path, 0o400)
        return counts
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _dedup_existing_reasoning(conn: sqlite3.Connection) -> int:
    """Deduplicate identical non-empty ``reasoning`` == ``reasoning_content`` on retained messages."""
    rows = conn.execute(
        "SELECT id, reasoning, reasoning_content, display_metadata FROM messages "
        "WHERE role = 'assistant' AND reasoning IS NOT NULL AND reasoning != '' "
        "AND reasoning = reasoning_content"
    ).fetchall()
    updated = 0
    batch: list[tuple[str | None, str | None, int]] = []
    for msg_id, r_val, rc_val, raw_meta in rows:
        meta_obj = None
        if raw_meta:
            try:
                parsed = json.loads(raw_meta)
                if isinstance(parsed, dict):
                    meta_obj = parsed
            except (TypeError, ValueError):
                meta_obj = None
        new_r, _new_rc, new_meta = dedup_reasoning_fields(r_val, rc_val, meta_obj)
        if new_r is None and new_meta is not None:
            batch.append((None, json.dumps(new_meta), int(msg_id)))
            if len(batch) >= 500:
                conn.executemany(
                    "UPDATE messages SET reasoning = ?, display_metadata = ? WHERE id = ?",
                    batch,
                )
                updated += len(batch)
                batch.clear()
    if batch:
        conn.executemany(
            "UPDATE messages SET reasoning = ?, display_metadata = ? WHERE id = ?",
            batch,
        )
        updated += len(batch)
    return updated


def _reinstall_and_rebuild_fts(conn: sqlite3.Connection) -> dict[str, bool]:
    """Reinstall current FTS5 DDL (with archived trigram exclusion) and rebuild both indexes."""
    _drop_fts_triggers(conn)
    conn.execute("DROP VIEW IF EXISTS messages_fts_src")
    conn.execute("DROP VIEW IF EXISTS messages_fts_trigram_src")
    conn.execute("DROP TABLE IF EXISTS messages_fts")
    conn.execute("DROP TABLE IF EXISTS messages_fts_trigram")

    conn.executescript(FTS_SQL)
    trigram_ok = True
    try:
        conn.executescript(FTS_TRIGRAM_SQL)
    except sqlite3.OperationalError as exc:
        if not _is_trigram_unavailable_error(exc):
            raise
        trigram_ok = False
        for name in _FTS_SESSION_TRIGRAM_TRIGGERS:
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")

    conn.execute("DELETE FROM state_meta WHERE key IN ('fts_stale', 'fts_rebuild_deferral', 'fts_rebuild_high_water', 'fts_rebuild_progress')")
    conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
    conn.execute("INSERT INTO messages_fts(messages_fts, rank) VALUES('integrity-check', 1)")
    if trigram_ok:
        conn.execute("INSERT INTO messages_fts_trigram(messages_fts_trigram) VALUES('rebuild')")
        conn.execute("INSERT INTO messages_fts_trigram(messages_fts_trigram, rank) VALUES('integrity-check', 1)")

    if _table_exists(conn, "schema_version"):
        if conn.execute("SELECT 1 FROM schema_version LIMIT 1").fetchone() is None:
            conn.execute("INSERT INTO schema_version(version) VALUES (?)", (SCHEMA_VERSION,))
        else:
            conn.execute("UPDATE schema_version SET version = ? WHERE version < ?", (SCHEMA_VERSION, SCHEMA_VERSION))
    conn.execute(
        "INSERT INTO state_meta(key, value) VALUES('fts_storage_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(FTS_STORAGE_VERSION),),
    )
    return {"base_rebuilt": True, "trigram_rebuilt": trigram_ok}


def _db_file_bytes(db_path: Path) -> int:
    total = db_path.stat().st_size if db_path.exists() else 0
    for suffix in ("-wal", "-shm"):
        side = Path(f"{db_path}{suffix}")
        if side.exists():
            total += side.stat().st_size
    return total


def export_and_compact_cold_archive(
    db_path: Path,
    *,
    archive_out: Path | None = None,
    backup_out: Path | None = None,
    sources: Sequence[str] = _DEFAULT_SOURCES,
    include_other_older_than_days: float | None = None,
    ttl_days: float = RETRY_HORIZON_S / 86400.0,
    dry_run: bool = False,
    offline: bool = False,
    overwrite: bool = False,
    skip_backup: bool = False,
) -> dict[str, Any]:
    """Run dry-run inspection or full verified cold-archive export + compaction on *db_path*."""
    db_path = Path(db_path).resolve()
    if not db_path.is_file():
        raise FileNotFoundError(f"Source database not found: {db_path}")

    size_before = _db_file_bytes(db_path)

    if dry_run:
        ro = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=10.0)
        try:
            ro.execute("PRAGMA query_only = 1")
            export_ids = select_exportable_sessions(
                ro, sources=sources, include_other_older_than_days=include_other_older_than_days,
            )
            exp_msgs = sum(
                ro.execute(
                    f"SELECT COUNT(*) FROM messages WHERE session_id IN ({_placeholders(len(c))})", c,
                ).fetchone()[0]
                for c in _chunks(export_ids)
            )
            conv_gen = (
                ro.execute("SELECT COUNT(*) FROM conversation_generations").fetchone()[0]
                if _table_exists(ro, "conversation_generations")
                else 0
            )
            unarchived = ro.execute("SELECT COUNT(*) FROM sessions WHERE COALESCE(archived, 0) = 0").fetchone()[0]
            return {
                "dry_run": True,
                "db_path": str(db_path),
                "size_before_bytes": size_before,
                "exportable_sessions": len(export_ids),
                "exportable_messages": exp_msgs,
                "unarchived_sessions_retained": unarchived,
                "conversation_generations_retained": conv_gen,
            }
        finally:
            ro.close()

    if not offline:
        raise RuntimeError("Live compaction requires --offline after confirming writers are stopped.")
    if archive_out is None:
        raise ValueError("--archive-out is required unless --dry-run is specified.")

    archive_out = Path(archive_out).resolve()
    verify_no_active_writers(db_path)

    actual_backup: Path | None = None
    if not skip_backup:
        actual_backup = (
            Path(backup_out).resolve()
            if backup_out is not None
            else archive_out.with_name(archive_out.stem + ".pre-backup" + archive_out.suffix)
        )
        create_verified_backup(db_path, actual_backup, overwrite=overwrite)

    # Read-only pass to select & export cold archive, then verify parity BEFORE mutating source DB.
    ro = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=10.0)
    try:
        ro.execute("PRAGMA query_only = 1")
        export_ids = select_exportable_sessions(
                ro, sources=sources, include_other_older_than_days=include_other_older_than_days,
            )
        exported_counts = _export_to_cold_archive(
            ro,
            archive_out,
            export_ids,
            source_db_path=db_path,
            sources=sources,
            overwrite=overwrite,
        )
    finally:
        ro.close()

    # Now mutate source DB with active-writer lock verified.
    verify_no_active_writers(db_path)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conv_gen_before = (
            conn.execute("SELECT COUNT(*) FROM conversation_generations").fetchone()[0]
            if _table_exists(conn, "conversation_generations")
            else 0
        )
        unarchived_before = conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE COALESCE(archived, 0) = 0"
        ).fetchone()[0]

        # Drop FTS triggers before bulk delete; FTS indexes are rebuilt cleanly below.
        _drop_fts_triggers(conn)

        deleted_messages = 0
        deleted_sessions = 0
        if export_ids:
            export_set = set(export_ids)
            conn.execute("BEGIN IMMEDIATE")
            # Clear parent_session_id pointers into or within export_ids so FK never blocks chunk deletes.
            for chunk in _chunks(export_ids):
                ph = _placeholders(len(chunk))
                conn.execute(f"UPDATE sessions SET parent_session_id = NULL WHERE parent_session_id IN ({ph})", chunk)

            for chunk in _chunks(export_ids):
                ph = _placeholders(len(chunk))
                if _table_exists(conn, "worker_receipts") and _table_exists(conn, "worker_executions"):
                    conn.execute(
                        f"DELETE FROM worker_receipts WHERE execution_id IN "
                        f"(SELECT execution_id FROM worker_executions WHERE session_id IN ({ph}) AND status = 'terminal')",
                        chunk,
                    )
                if _table_exists(conn, "worker_executions"):
                    conn.execute(f"DELETE FROM worker_executions WHERE session_id IN ({ph}) AND status = 'terminal'", chunk)
                if _table_exists(conn, "session_admissions"):
                    # Clean associated state_meta admission results & tombstones first
                    adm_ids = [
                        r[0]
                        for r in conn.execute(
                            f"SELECT admission_id FROM session_admissions WHERE target_session_id IN ({ph}) AND status = 'terminal'",
                            chunk,
                        ).fetchall()
                    ]
                    if adm_ids:
                        conn.executemany(
                            "DELETE FROM state_meta WHERE key IN (?, ?)",
                            [(ADMISSION_PREFIX + aid, RESULT_PREFIX + aid) for aid in adm_ids],
                        )
                    conn.execute(f"DELETE FROM session_admissions WHERE target_session_id IN ({ph}) AND status = 'terminal'", chunk)
                if _table_exists(conn, "session_activity_steps"):
                    conn.execute(f"DELETE FROM session_activity_steps WHERE session_id IN ({ph})", chunk)
                if _table_exists(conn, "usage_events"):
                    conn.execute(f"DELETE FROM usage_events WHERE session_id IN ({ph})", chunk)
                if _table_exists(conn, "session_model_usage"):
                    conn.execute(f"DELETE FROM session_model_usage WHERE session_id IN ({ph})", chunk)
                deleted_messages += conn.execute(f"DELETE FROM messages WHERE session_id IN ({ph})", chunk).rowcount or 0
                deleted_sessions += conn.execute(f"DELETE FROM sessions WHERE id IN ({ph})", chunk).rowcount or 0
                conn.executemany(
                    "DELETE FROM state_meta WHERE key = ?",
                    [(POLICY_PREFIX + sid,) for sid in chunk],
                )

            if _table_exists(conn, "work_launches"):
                wl_del: list[tuple[str,]] = []
                for lid, launcher_sid, child_sid in conn.execute(
                    "SELECT launch_id, launcher_session_id, child_session_id "
                    "FROM work_launches WHERE finished_at IS NOT NULL"
                ).fetchall():
                    if child_sid in export_set and (
                        launcher_sid in export_set
                        or conn.execute("SELECT 1 FROM sessions WHERE id = ?", (launcher_sid,)).fetchone() is None
                    ):
                        wl_del.append((lid,))
                if wl_del:
                    conn.executemany("DELETE FROM work_launches WHERE launch_id = ?", wl_del)

            conn.commit()

        conn.execute("BEGIN IMMEDIATE")
        deleted_system_prompts = 0
        if _table_exists(conn, "system_prompts"):
            deleted_system_prompts = conn.execute(
                "DELETE FROM system_prompts WHERE NOT EXISTS "
                "(SELECT 1 FROM sessions WHERE system_prompt_hash = system_prompts.hash)"
            ).rowcount or 0
        ttl_stats = prune_expired_state_meta(conn, older_than=float(ttl_days) * 86400.0)
        deduped_reasoning = _dedup_existing_reasoning(conn)
        conn.commit()

        fts_stats = _reinstall_and_rebuild_fts(conn)
        conn.commit()

        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        ic = conn.execute("PRAGMA integrity_check").fetchall()
        if ic != [("ok",)]:
            raise RuntimeError(f"Compacted DB integrity_check failed: {ic}")
        fk = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk:
            raise RuntimeError(f"Compacted DB foreign_key_check failed: {fk[:10]}")

        conv_gen_after = (
            conn.execute("SELECT COUNT(*) FROM conversation_generations").fetchone()[0]
            if _table_exists(conn, "conversation_generations")
            else 0
        )
        unarchived_after = conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE COALESCE(archived, 0) = 0"
        ).fetchone()[0]
        if conv_gen_after != conv_gen_before:
            raise RuntimeError(
                f"conversation_generations invariant violated: before={conv_gen_before} after={conv_gen_after}"
            )
        if unarchived_after != unarchived_before:
            raise RuntimeError(
                f"archived=0 retention invariant violated: before={unarchived_before} after={unarchived_after}"
            )
    finally:
        conn.close()

    size_after = _db_file_bytes(db_path)
    return {
        "dry_run": False,
        "db_path": str(db_path),
        "archive_out": str(archive_out),
        "backup_out": str(actual_backup) if actual_backup else None,
        "size_before_bytes": size_before,
        "size_after_bytes": size_after,
        "exported_counts": exported_counts,
        "deleted_sessions": deleted_sessions,
        "deleted_messages": deleted_messages,
        "deleted_system_prompts": deleted_system_prompts,
        "ttl_pruned": ttl_stats,
        "deduped_reasoning_rows": deduped_reasoning,
        "fts": fts_stats,
        "unarchived_sessions_retained": unarchived_after,
        "conversation_generations_retained": conv_gen_after,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="Path to source state.db")
    parser.add_argument("--archive-out", type=Path, help="Output cold-archive SQLite path")
    parser.add_argument("--backup-out", type=Path, help="Pre-maintenance backup SQLite path")
    parser.add_argument("--sources", default=",".join(_DEFAULT_SOURCES), help="Comma-separated archived sources to export")
    parser.add_argument(
        "--include-other-older-than-days",
        type=float,
        default=None,
        help="Also export archived=1 sessions from any other source older than N days",
    )
    parser.add_argument("--ttl-days", type=float, default=RETRY_HORIZON_S / 86400.0, help="TTL days for state_meta pruning")
    parser.add_argument("--dry-run", action="store_true", help="Read-only projection without mutating any DB")
    parser.add_argument("--offline", "--allow-offline", dest="offline", action="store_true", help="Confirm writers are stopped for offline compaction")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing --archive-out / --backup-out")
    parser.add_argument("--skip-backup", action="store_true", help="Skip pre-maintenance backup (for disposable test copies)")
    parser.add_argument("--json", action="store_true", help="Print JSON summary")
    args = parser.parse_args(list(argv) if argv is not None else None)

    sources = tuple(s.strip() for s in args.sources.split(",") if s.strip())
    result = export_and_compact_cold_archive(
        args.db,
        archive_out=args.archive_out,
        backup_out=args.backup_out,
        sources=sources,
        include_other_older_than_days=args.include_other_older_than_days,
        ttl_days=args.ttl_days,
        dry_run=args.dry_run,
        offline=args.offline,
        overwrite=args.overwrite,
        skip_backup=args.skip_backup,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
