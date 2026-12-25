"""Durable restart-cancellation receipts for the legacy, deliberately process-local queue.

These are NOT a second execution queue. The existing state_meta store holds the acceptance
obligation before we acknowledge it. A missing runtime cancels an undrained input; it never
replays it. Dispatch transfers to the ordinary turn/crash-marker path. No authority epoch is
created here: doing so would retire the canonical gateway sharing this database.
"""
from __future__ import annotations

import os
import uuid
from contextlib import contextmanager

from tui_gateway.store_handles import borrow_persistence


#: Bookkeeping of the receipt that no client is sent.
PRIVATE_FIELDS = ('runtime_id', 'writer_pid', 'writer_start_time', 'submission_ids')


@contextmanager
def _queue_runtime(db):
    with borrow_persistence(db) as persistence:
        if persistence is None:
            raise RuntimeError("local queue receipts require session storage")
        yield persistence.runtime


def accept(db, session, envelope):
    """Commit before acknowledgement, including isolated-compute queues with no user row."""
    existing = envelope.get('_queue_receipt')
    from tui_gateway.turn_marker import _writer_identity
    receipt = {**(existing or {}), 'input_id': existing['input_id'] if existing else uuid.uuid4().hex,
               'session_id': existing['session_id'] if existing else session['session_key'],
               'runtime_id': session.setdefault('_queue_owner', uuid.uuid4().hex),
               'submission_ids': envelope.get('_submission_ids', []),
               'status': 'queued', 'outcome': None, 'user': envelope['text'], **_writer_identity()}
    with _queue_runtime(db) as runtime:
        runtime.accept_local_receipt(receipt)
    envelope['_queue_receipt'] = receipt
    return receipt


def disposition(db, envelope, outcome):
    """Write the queue's cancellation or transfer BEFORE dropping its envelope."""
    receipt = envelope.get('_queue_receipt')
    if receipt is None:
        return
    status = {'dispatched': 'transferred', 'unknown': 'unknown'}.get(outcome, 'terminal')
    updated = {**receipt, 'status': status, 'outcome': None if outcome == 'unknown' else outcome}
    with _queue_runtime(db) as runtime:
        envelope['_queue_receipt'] = runtime.settle_local_receipt(updated)


def classify_receipt(receipt, live_sessions):
    """Classify a local queue receipt's owner liveness against *live_sessions*."""
    from tui_gateway.turn_marker import marker_writer_state

    runtime = next((r for r in list(live_sessions.values())
                    if r.get('_queue_owner') == receipt['runtime_id'] and not r.get('_finalized')), None)
    if runtime is not None:
        return "unsettled" if receipt['input_id'] in runtime.get('_unsettled_local_queue', {}) else "live"
    if receipt.get('writer_pid') == os.getpid() or marker_writer_state(receipt) == 'dead':
        return "lost"
    return "live"


def snapshot(db, session_id, live_sessions):
    """Recover undrained obligations, even after transcript cleanup deactivated their user rows.

    A same-process detached runtime is still an owner; a new window with the same stored
    session id cannot inherit an old promise. A foreign writer must be provably dead.
    """
    with _queue_runtime(db) as runtime:
        receipts = runtime.reconcile_local_receipts(session_id, lambda r: classify_receipt(r, live_sessions))
    return [{k: v for k, v in receipt.items() if k not in PRIVATE_FIELDS}
            for receipt in receipts]
