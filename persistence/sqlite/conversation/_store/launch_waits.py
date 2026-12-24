"""Waits: a ``work_launches`` process row that a thread's brief is still owed a result for.

``awaited`` says the result is owed now, ``root_admission_id`` names the brief (a ``thread-`` admission in this same
store) and ``continuation_admission_id`` the turn that got the result. Every release is a compare-and-set on
``awaited = 1``, so the first one wins. The ``*_on_conn`` functions run inside the caller's write transaction.
"""
from __future__ import annotations

import json
import time
from collections.abc import Iterable, Mapping
from typing import Any

from persistence.core.errors import AuthorityRefusal
from session_rules.launches import WAIT_LIMIT_S, is_brief

from ...authority._runtime import _epoch
from .launches import bind_launch, record_launch
from .sessions import _LINEAGE_CTE_SQL

#: Prefix of the fence in ``sessions.settle_after_run`` while a brief's background results are owed.
WAIT_FENCE = 'wait:'
#: ``state_meta`` key prefix of a running turn whose thread was stopped: from then on it may not wait for anything.
_STOP_FENCE = 'thread.stop_fence.'
_AUTOMATION = 'automation:'
_PROCESS = 'process:'


def format_wait_fence(root_admission_id: str) -> str:
    return WAIT_FENCE + root_admission_id


def arm_wait(holder, launch: Mapping[str, Any], *, root_admission_id: str, cap: int) -> bool:
    """Record that ``root_admission_id`` is owed this process's result. True once armed for it; False when an earlier
    brief already waits on it, and keeps it. Strict: a refusal, or any storage error, means nothing is owed. One that
    loses to a stop is recorded as if the stop had ended it, so the stop can name the process."""
    launch_id = launch['launch_id']

    def write(conn):
        root = conn.execute('SELECT status FROM session_admissions WHERE admission_id=?',
                            (root_admission_id,)).fetchone()
        if root is None:
            raise AuthorityRefusal('root_not_here')  # another profile's store: the wait could never be released
        # Only a running turn of the brief can arm. An abandoned tool thread must not, after a stop or a settle.
        running = [root_admission_id] if root['status'] == 'started' else [row[0] for row in conn.execute(
            "SELECT c.admission_id FROM work_launches w JOIN session_admissions c ON c.admission_id=w.continuation_admission_id "
            "WHERE w.root_admission_id=? AND w.release_reason='admitted' AND c.status='started'", (root_admission_id,))]
        if not running:
            raise AuthorityRefusal('turn_ended')
        try:
            record_launch(conn, **launch)  # idempotent: repairs a dropped best-effort write
            bind_launch(conn, launch_id, backend_ref=launch['backend_ref'])
        except ValueError as exc:
            raise AuthorityRefusal('launch_conflict') from exc
        row = conn.execute('SELECT awaited, root_admission_id, finished_at FROM work_launches WHERE launch_id=?',
                           (launch_id,)).fetchone()
        if row['finished_at'] is not None:
            raise AuthorityRefusal('already_finished')
        if conn.execute(f'SELECT 1 FROM state_meta WHERE key IN ({_marks(running)}) LIMIT 1',
                        [_STOP_FENCE + turn for turn in running]).fetchone() is not None:
            now = time.time()
            conn.execute("UPDATE work_launches SET awaited=0, root_admission_id=?, awaited_at=?, released_at=?, "
                         "continuation_admission_id=NULL, release_reason='stopped' WHERE launch_id=?",
                         (root_admission_id, now, now, launch_id))
            return None
        if row['awaited']:
            return row['root_admission_id'] == root_admission_id
        used = conn.execute('SELECT COALESCE(SUM(awaited),0) + COUNT(DISTINCT continuation_admission_id) '
                            'FROM work_launches WHERE root_admission_id=?', (root_admission_id,)).fetchone()[0]
        if used >= cap:
            raise AuthorityRefusal('follow_up_cap')
        conn.execute('UPDATE work_launches SET awaited=1, root_admission_id=?, awaited_at=?, '
                     'continuation_admission_id=NULL, released_at=NULL, release_reason=NULL WHERE launch_id=?',
                     (root_admission_id, time.time(), launch_id))
        return True

    armed = holder._execute_write(write)
    if armed is None:  # refused only now: raising inside the write would roll the record back
        raise AuthorityRefusal('turn_ended', detail='stopped')
    return armed


def completion_launch_ids(principal_id: str, request_id: str, payload: Mapping[str, Any]) -> list[str]:
    """The launches a process completion reports; empty for every other admission."""
    if not principal_id.startswith(_AUTOMATION):
        return []
    descriptor = payload.get('local_automation_v1')
    identities = (descriptor.get('identities') if isinstance(descriptor, Mapping) else None) or [request_id]
    found = {}
    for identity in identities:
        try:
            parts = json.loads(identity)
        except (TypeError, ValueError):
            continue
        if isinstance(parts, list) and len(parts) > 1 and parts[0] == 'completion' and isinstance(parts[1], str):
            found[_PROCESS + parts[1]] = None
    return list(found)


def link_continuation_on_conn(conn, *, admission_id: str, principal_id: str, request_id: str,
                              payload: Mapping[str, Any], folded_id: str | None) -> None:
    """Hand the open waits of a just-inserted completion to it. ``wait_released`` when every one of its results was
    stopped, read or timed out; ``stale_generation`` for a fold that would mix a thread's result with one a person is
    waiting for (the caller admits it unfolded). Either rolls the insert and the fold back."""
    launch_ids = completion_launch_ids(principal_id, request_id, payload)
    if not launch_ids:
        return
    rows = {row['launch_id']: row for row in conn.execute(
        'SELECT launch_id, awaited, continuation_admission_id FROM work_launches '
        f"WHERE launch_id IN ({_marks(launch_ids)}) AND root_admission_id IS NOT NULL", launch_ids)}
    fresh = [lid for lid, row in rows.items() if row['awaited']]
    if folded_id is not None:
        carried = any(row['continuation_admission_id'] == folded_id for row in rows.values())
        if carried != bool(fresh) or (rows and not fresh):
            raise AuthorityRefusal('stale_generation')
    if rows and not fresh and len(rows) == len(launch_ids):
        raise AuthorityRefusal('wait_released')
    conn.executemany("UPDATE work_launches SET awaited=0, released_at=?, release_reason='admitted', "
                     'continuation_admission_id=? WHERE launch_id=? AND awaited=1',
                     [(time.time(), admission_id, lid) for lid in fresh])
    if folded_id is not None:
        conn.execute('UPDATE work_launches SET continuation_admission_id=? WHERE continuation_admission_id=?',
                     (admission_id, folded_id))


def root_of_on_conn(conn, admission_id: str, principal_id: str) -> str | None:
    """The brief a claimed follow-up answers, the newest when a fold carries several. A turn that only READ an
    awaited result (``consumed``) is nobody's follow-up, and neither is a person's turn."""
    if not principal_id.startswith(_AUTOMATION):
        return None
    row = conn.execute(
        'SELECT w.root_admission_id FROM work_launches w JOIN session_admissions r ON r.admission_id=w.root_admission_id '
        "WHERE w.continuation_admission_id=? AND w.release_reason='admitted' ORDER BY r.seq DESC LIMIT 1",
        (admission_id,)).fetchone()
    return row[0] if row is not None else None


def open_wait_root_on_conn(conn, session_ids: Iterable[str]) -> str | None:
    """The newest brief of these sessions that is still owed something: an awaited process, or a follow-up that has
    not run to its end. The one open-wait check; every writer that settles a chat asks it."""
    ids = list(session_ids)
    marks = _marks(ids)
    row = conn.execute(f"""
        SELECT admission_id FROM (
            SELECT r.admission_id, r.seq FROM work_launches w CROSS JOIN session_admissions r
                ON r.admission_id=w.root_admission_id
            WHERE w.awaited=1 AND r.target_session_id IN ({marks})
            UNION ALL
            SELECT r.admission_id, r.seq FROM session_admissions c
                CROSS JOIN work_launches w ON w.continuation_admission_id=c.admission_id
                CROSS JOIN session_admissions r ON r.admission_id=w.root_admission_id
            WHERE c.target_session_id IN ({marks}) AND c.status IN ('queued','started')
              AND w.release_reason='admitted'
        ) ORDER BY seq DESC LIMIT 1""", [*ids, *ids]).fetchone()
    return row[0] if row is not None else None


def follows_root_on_conn(conn, admission_id: str, root_admission_id: str) -> bool:
    """``admission_id`` reports a result ``root_admission_id`` was owed."""
    return conn.execute(
        "SELECT 1 FROM work_launches WHERE continuation_admission_id=? AND root_admission_id=? "
        "AND release_reason='admitted' LIMIT 1", (admission_id, root_admission_id)).fetchone() is not None


def release_wait(holder, launch_id: str, reason: str, consumer: str | None = None) -> str | None:
    """End one wait without a completion turn. ``consumer`` is the admission that got the result. Returns the
    thread's session id (empty when its brief was deleted), or None when nothing was awaited."""
    def write(conn):
        row = conn.execute(
            'SELECT w.root_admission_id AS root, r.seq, r.target_session_id AS session_id FROM work_launches w '
            'LEFT JOIN session_admissions r ON r.admission_id=w.root_admission_id '
            'WHERE w.launch_id=? AND w.awaited=1', (launch_id,)).fetchone()
        if row is None:
            return None
        link, own = _consumer(conn, row, reason, consumer)
        conn.execute('UPDATE work_launches SET awaited=0, released_at=?, release_reason=?, '
                     'continuation_admission_id=? WHERE launch_id=? AND awaited=1', (time.time(), reason, link, launch_id))
        if not own and row['session_id']:  # whichever brief it was armed on: a thread that lost a result stays listed
            _clear_fence(conn, row['session_id'], WAIT_FENCE + '*')
        return row['session_id'] or ''

    return holder._execute_write(write)


def _consumer(conn, row, reason, consumer) -> tuple[str | None, bool]:
    """``(link, own)``: the admission to report this result under, and whether the brief's own chain has it, so an
    armed settle still has a completion to fire on."""
    if consumer is None or row['seq'] is None:
        return None, False
    if consumer == row['root']:
        return None, True
    turn = conn.execute('SELECT seq, request_id, status FROM session_admissions WHERE admission_id=?', (consumer,)).fetchone()
    if turn is None or is_brief(turn['request_id']):
        return None, False
    own = turn['status'] != 'terminal' and (
        reason == 'admitted' or follows_root_on_conn(conn, consumer, row['root']))
    # A turn that ran before its brief (the brief took this wait over while queued) cannot be its follow-up.
    linked = reason in ('admitted', 'consumed') and turn['seq'] > row['seq']
    return (consumer if linked else None), own


def _clear_fence(conn, session_id: str, fence: str = '*') -> None:
    """Clear an armed settle that matches the glob ``fence`` across the chat's compression lineage."""
    conn.execute(
        _LINEAGE_CTE_SQL + 'UPDATE sessions SET settle_after_run=NULL, runtime_revision=runtime_revision+1 '
        'WHERE id IN (SELECT id FROM lineage) AND settle_after_run GLOB ?',
        (session_id, session_id, fence))


def release_thread_waits(holder, session_ids: Iterable[str], *, epoch: int) -> dict[str, list]:
    """The stop cascade, one transaction: these chats' waits are ``stopped``, their queued follow-ups cancelled, any
    armed settle cleared, and the turn that runs now fenced: it is interrupted only after this, and until it has ended
    ``arm_wait`` refuses it. ``processes`` also lists what still runs of a brief that had already ended, and what an
    earlier stop released but could not kill; ``roots`` are the briefs this call ended."""
    ids = list(session_ids)
    marks = _marks(ids)

    def write(conn):
        _epoch(conn, epoch)
        conn.execute(f"INSERT OR REPLACE INTO state_meta(key,value) SELECT '{_STOP_FENCE}'||admission_id,'1' "
                     f"FROM session_admissions WHERE target_session_id IN ({marks}) AND status='started'", ids)
        owed = conn.execute(
            'SELECT w.launch_id, w.backend_ref, w.title, w.awaited, w.root_admission_id FROM session_admissions r '
            'CROSS JOIN work_launches w ON w.root_admission_id=r.admission_id '
            f"WHERE r.target_session_id IN ({marks}) AND (w.awaited=1 "
            "OR (w.release_reason IN ('stopped','root_ended') AND w.finished_at IS NULL)) "
            'ORDER BY w.created_at, w.launch_id', ids).fetchall()
        queued = conn.execute(
            'SELECT DISTINCT c.admission_id, w.root_admission_id FROM session_admissions c '
            'CROSS JOIN work_launches w ON w.continuation_admission_id=c.admission_id '
            f"WHERE c.target_session_id IN ({marks}) AND c.status='queued' AND w.release_reason='admitted' "
            f"AND substr(c.principal_id,1,{len(_AUTOMATION)})='{_AUTOMATION}' ORDER BY c.seq", ids).fetchall()
        conn.executemany("UPDATE work_launches SET awaited=0, released_at=?, release_reason='stopped' "
                         "WHERE launch_id=? AND (awaited=1 OR release_reason='root_ended')",
                         [(time.time(), row['launch_id']) for row in owed])
        cancelled = list(dict.fromkeys(row['admission_id'] for row in queued))
        _cancel_queued(conn, cancelled)
        for session_id in ids:
            _clear_fence(conn, session_id)
        return {
            'processes': [{'launch_id': row['launch_id'], 'process_id': row['backend_ref'], 'title': row['title']} for row in owed],
            'cancelled_follow_ups': cancelled,
            'roots': list(dict.fromkeys([*(row['root_admission_id'] for row in owed if row['awaited']),
                                         *(row['root_admission_id'] for row in queued)])),
        }

    return holder._execute_write(write)


def clear_stop_fence_on_conn(conn, admission_id: str) -> None:
    """The turn a stop fenced no longer runs, so it can arm nothing."""
    conn.execute('DELETE FROM state_meta WHERE key=?', (_STOP_FENCE + admission_id,))


def end_root_on_conn(conn, admission_id: str) -> list[str]:
    """A brief ended without completing. Its queued follow-ups are cancelled, never moved: their place ahead of a
    later brief would run them first. Its running processes go to the next queued brief of the thread, and whatever
    is left is ``root_ended``. Returns the cancelled follow-ups; no-op for an admission nothing was armed under."""
    if conn.execute('SELECT 1 FROM work_launches WHERE root_admission_id=? LIMIT 1', (admission_id,)).fetchone() is None:
        return []
    cancelled = [row[0] for row in conn.execute(
        'SELECT DISTINCT c.admission_id FROM work_launches w JOIN session_admissions c ON c.admission_id=w.continuation_admission_id '
        "WHERE w.root_admission_id=? AND w.release_reason='admitted' AND c.status='queued' "
        f"AND substr(c.principal_id,1,{len(_AUTOMATION)})='{_AUTOMATION}' "
        # One that also carries a result for a brief that has not failed stays.
        'AND NOT EXISTS (SELECT 1 FROM work_launches o JOIN session_admissions r ON r.admission_id=o.root_admission_id '
        "WHERE o.continuation_admission_id=c.admission_id AND r.admission_id!=w.root_admission_id "
        "AND (r.status!='terminal' OR r.outcome='completed')) ORDER BY c.seq", (admission_id,))]
    _cancel_queued(conn, cancelled)
    heir = conn.execute(
        'SELECT n.admission_id, n.request_id FROM session_admissions r JOIN session_admissions n ON n.target_session_id=r.target_session_id '
        "WHERE r.admission_id=? AND n.status='queued' AND n.admission_id!=r.admission_id ORDER BY n.seq", (admission_id,))
    heir_id = next((row['admission_id'] for row in heir if is_brief(row['request_id'])), None)
    if heir_id is not None:  # ``awaited_at`` stays: a hand-over never extends the wait limit
        conn.execute('UPDATE work_launches SET root_admission_id=? WHERE root_admission_id=? AND awaited=1 AND finished_at IS NULL',
                     (heir_id, admission_id))
    conn.execute("UPDATE work_launches SET awaited=0, released_at=?, release_reason='root_ended' "
                 'WHERE root_admission_id=? AND awaited=1', (time.time(), admission_id))
    return cancelled


def adopt_waits_on_conn(conn, admission_id: str, session_id: str) -> None:
    """A new brief takes over what an ended one of this thread left running (``mode=interrupt`` admits it just after)."""
    conn.execute(
        'UPDATE work_launches SET awaited=1, root_admission_id=?, released_at=NULL, release_reason=NULL '
        'WHERE launch_id IN (SELECT w.launch_id FROM session_admissions r '
        'CROSS JOIN work_launches w ON w.root_admission_id=r.admission_id '
        "WHERE r.target_session_id=? AND w.release_reason='root_ended' AND w.finished_at IS NULL "
        'AND w.continuation_admission_id IS NULL AND w.awaited_at>?)',
        (admission_id, session_id, time.time() - WAIT_LIMIT_S))


def cancelled_follow_ups(holder, root_admission_id: str) -> tuple[str, ...]:
    with holder._read_ctx() as conn:
        return cancelled_follow_ups_on_conn(conn, root_admission_id)


def cancelled_follow_ups_on_conn(conn, root_admission_id: str) -> tuple[str, ...]:
    """What ``end_root_on_conn`` cancelled, for a retry that finds the brief's ending already committed."""
    return tuple(row[0] for row in conn.execute(
        'SELECT DISTINCT c.admission_id FROM work_launches w '
        'JOIN session_admissions r ON r.admission_id=w.root_admission_id '
        'JOIN session_admissions c ON c.admission_id=w.continuation_admission_id '
        "WHERE w.root_admission_id=? AND w.release_reason='admitted' AND r.status='terminal' AND r.outcome!='completed' "
        "AND c.status='terminal' AND c.outcome='cancelled' ORDER BY c.seq", (root_admission_id,)))


_WAIT_SQL = ('SELECT w.launch_id, w.backend_ref AS process_id, w.title, w.awaited, w.awaited_at, w.released_at, w.release_reason, '
             'w.root_admission_id, w.continuation_admission_id, w.finished_at, r.target_session_id AS session_id '
             'FROM work_launches w LEFT JOIN session_admissions r ON r.admission_id=w.root_admission_id ')


def open_waits(holder) -> list[dict[str, Any]]:
    """Every wait open in this store, oldest first."""
    with holder._read_ctx() as conn:
        return [dict(row) for row in conn.execute(_WAIT_SQL + 'WHERE w.awaited=1 ORDER BY w.awaited_at')]


def get_wait(holder, launch_id: str) -> dict[str, Any] | None:
    """One launch's wait, open or released; None when no brief ever waited on it."""
    with holder._read_ctx() as conn:
        row = conn.execute(_WAIT_SQL + 'WHERE w.launch_id=? AND w.root_admission_id IS NOT NULL', (launch_id,)).fetchone()
    return dict(row) if row is not None else None


def stale_process_launches(holder, before: float) -> list[str]:
    """Process launches still open from before ``before`` that nobody is waiting on now."""
    with holder._read_ctx() as conn:
        return [row[0] for row in conn.execute(
            f"SELECT launch_id FROM work_launches WHERE launch_id GLOB '{_PROCESS}*' AND finished_at IS NULL "
            'AND awaited=0 AND created_at<?', (before,))]


def _cancel_queued(conn, admission_ids: Iterable[str]) -> None:
    conn.executemany("UPDATE session_admissions SET status='terminal',outcome='cancelled' "
                     "WHERE admission_id=? AND status='queued'", [(aid,) for aid in admission_ids])


def _marks(values) -> str:
    return ','.join('?' * len(values))
