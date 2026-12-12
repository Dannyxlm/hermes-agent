"""Restart reconciliation on the caller's existing session holder. No queue replay."""

from __future__ import annotations

import json

from .._state.common import LEGACY_QUEUE_RECEIPT_PREFIX as _PREFIX
from ..conversation._store.compression import get_compression_lineage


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
    lineage = get_compression_lineage(holder, session_id) or [session_id]

    def read(conn):
        out = []
        placeholders = ','.join('?' for _ in lineage)
        rows = conn.execute(f'SELECT key,value FROM state_meta WHERE key LIKE ? '
                            f'AND json_extract(value,\'$.session_id\') IN ({placeholders})',
                            (_PREFIX + '%', *lineage)).fetchall()
        for stored in rows:
            receipt = json.loads(stored['value'])
            owner = classify(receipt)
            if owner == 'unsettled' and receipt['status'] not in {'terminal', 'unknown'}:
                receipt.update(status='unknown', outcome=None, reason='terminal_receipt_unsaved')
            elif owner == 'lost' and receipt['status'] in {'queued', 'transferred'}:
                if receipt['status'] == 'queued':
                    receipt.update(status='terminal', outcome='cancelled', reason='backend_restart')
                else:
                    # A transferred input might have produced side effects. Never replay it.
                    receipt.update(status='unknown', outcome=None, reason='backend_restart_after_dispatch')
                conn.execute('UPDATE state_meta SET value=? WHERE key=?', (json.dumps(receipt), stored['key']))
            out.append(receipt)
        return out

    return holder._execute_write(read)
