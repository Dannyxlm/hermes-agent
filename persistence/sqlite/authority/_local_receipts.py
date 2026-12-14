"""Restart reconciliation on the caller's existing session holder. No queue replay."""

from __future__ import annotations

import json

from .._state.common import LEGACY_QUEUE_RECEIPT_PREFIX as _PREFIX
from ..conversation._store.compression import _compression_lineage_on


def _key(receipt):
    return _PREFIX + receipt['session_id'] + ':' + receipt['input_id']


def accept(holder, receipt):
    holder._execute_write(lambda conn: conn.execute(
        'INSERT INTO state_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
        (_key(receipt), json.dumps(receipt))))


def settle(holder, updated):
    def write(conn):
        row = conn.execute('SELECT value FROM state_meta WHERE key=?', (_key(updated),)).fetchone()
        if row is not None and (stored := json.loads(row['value']))['status'] == 'terminal':
            return stored  # A lost dispatch acknowledgement cannot undo an already committed completion.
        conn.execute('UPDATE state_meta SET value=? WHERE key=?', (json.dumps(updated), _key(updated)))
        return updated

    return holder._execute_write(write)


def reconcile(holder, session_id, classify):
    def read(conn, *, settled_only=False):
        lineage = _compression_lineage_on(holder, conn, session_id) or [session_id]
        out = []
        placeholders = ','.join('?' for _ in lineage)
        # GLOB uses the key index and treats underscores literally. Preserve
        # the prior table order when a family has several queued inputs.
        rows = conn.execute(f'SELECT key,value FROM state_meta WHERE key GLOB ? '
                            f'AND json_extract(value,\'$.session_id\') IN ({placeholders}) ORDER BY rowid',
                            (_PREFIX + '*', *lineage)).fetchall()
        records = [(stored['key'], json.loads(stored['value'])) for stored in rows]
        if settled_only and any(row.get('status') not in ('terminal', 'unknown') for _, row in records):
            return None
        for key, receipt in records:
            owner = classify(receipt)
            if owner == 'unsettled' and receipt['status'] not in {'terminal', 'unknown'}:
                receipt.update(status='unknown', outcome=None, reason='terminal_receipt_unsaved')
            elif owner == 'lost' and receipt['status'] in {'queued', 'transferred'}:
                if receipt['status'] == 'queued':
                    receipt.update(status='terminal', outcome='cancelled', reason='backend_restart')
                else:
                    # A transferred input might have produced side effects. Never replay it.
                    receipt.update(status='unknown', outcome=None, reason='backend_restart_after_dispatch')
                conn.execute('UPDATE state_meta SET value=? WHERE key=?', (json.dumps(receipt), key))
            out.append(receipt)
        return out

    # Only a fresh, pinned snapshot can prove that there is nothing to repair.
    # Never inherit an older caller's snapshot or hold a reader across a write.
    if holder._pinned_read_conn() is None:
        with holder.transcript_read_snapshot() as consistent:
            if consistent.pinned:
                with holder._read_ctx() as conn:
                    settled = read(conn, settled_only=True)
                if settled is not None and consistent():
                    return settled

    # Re-select the entire family under BEGIN IMMEDIATE. Another process may
    # have completed a turn, accepted another input or rotated to a new tip.
    return holder._execute_write(read)
