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
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from persistence.authority.vocabulary import RETRY_HORIZON_S
from persistence.core.admin import AdminUnsupported
from persistence_assembly import open_store_admin

_DEFAULT_SOURCES = ("cron", "subagent")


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
    store = open_store_admin(db_path, read_only=dry_run)
    if isinstance(store, AdminUnsupported):
        raise RuntimeError("Cold archive requires a file-backed store with physical administration.")
    return store.export_and_compact_cold_archive(
        archive_out=archive_out, backup_out=backup_out, sources=sources,
        include_other_older_than_days=include_other_older_than_days, ttl_days=ttl_days,
        dry_run=dry_run, offline=offline, overwrite=overwrite, skip_backup=skip_backup,
    )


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
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
