"""Profile-local launch provenance. It never grants access or changes session lineage."""
import json
import math
import time

from .optional_launch import transactional_launch
from session_rules.launches import TERMINAL_CAUSES, short_title

KINDS = frozenset({'helper', 'lane', 'teammate', 'check_in', 'check_in_run', 'process', 'background'})
RECORD_FIELDS = frozenset({'launch_id', 'kind', 'launcher_profile', 'launcher_session_id', 'child_profile',
                           'parent_launch_id', 'batch_id', 'batch_name', 'title', 'backend_ref', 'next_run_at'})


def thread_launch(holder, launch_id):
    with holder._read_ctx() as conn:
        return conn.execute(
            'SELECT child_session_id, launcher_profile, launcher_session_id FROM work_launches WHERE launch_id=?',
            (launch_id,)).fetchone()


def thread_parents(db, profile, lineages):
    """Opening chats for already-authorized rows; one indexed provenance read for the whole list.

    ``lineages`` contains only selected compression continuations, never ordinary forks.
    A parent link, launch kind or title alone is not evidence of a thread-tool launch.
    """
    if not lineages:
        return {}
    rows = db._read_all("""
        SELECT requested.key, w.launcher_session_id
        FROM json_each(?) requested JOIN json_each(requested.value) member
        -- Keep member outermost relative to w so both child keys are available for the lookup.
        CROSS JOIN work_launches w ON w.child_session_id=member.value
        WHERE w.launch_id GLOB 'thread:*' AND w.child_profile=?
            AND length(trim(w.launcher_session_id))>0
        ORDER BY w.created_at, w.launch_id
    """, (json.dumps(lineages), profile))
    result = {}
    for row in rows:
        result.setdefault(row['key'], row['launcher_session_id'])
    return result


def ancestor_thread_parents(db, profile, ids):
    """Only self or SELECTED compression ancestors can supply launch evidence.

    Never project forward: a malformed descendant binding must not relabel its human
    ancestor. The selected-step predicate also rejects ordinary branch/reset children
    and unselected siblings. Cycles and depth-capped walks provide no evidence.
    """
    from .compression import _CHAIN_CAP, _CHAIN_STEP_SQL

    if not ids:
        return {}
    step = _CHAIN_STEP_SQL.replace('parent.id = ?', 'parent.id = p.id')
    rows = db._read_all(f"""
        WITH RECURSIVE ancestors(key,id,depth,seen,cycle) AS (
            SELECT requested.value,s.id,0,'/' || hex(s.id) || '/',0
            FROM json_each(?) requested CROSS JOIN sessions s ON s.id=requested.value
            UNION ALL
            SELECT a.key,p.id,a.depth+1,a.seen || hex(p.id) || '/',
                instr(a.seen,'/' || hex(p.id) || '/')>0
            FROM ancestors a CROSS JOIN sessions s ON s.id=a.id
            JOIN sessions p ON p.id=s.parent_session_id
            WHERE a.depth < ? AND NOT a.cycle AND s.id=({step})
        )
        SELECT key,id FROM ancestors
        WHERE key NOT IN (SELECT key FROM ancestors WHERE cycle OR depth>=?)
    """, (json.dumps(ids), _CHAIN_CAP, _CHAIN_CAP))
    lineages = {}
    for row in rows:
        lineages.setdefault(row['key'], []).append(row['id'])
    return thread_parents(db, profile, lineages)


def exclude_threads_where(profile):
    """SQL list scope, before paging/counts. Only bound thread-tool provenance qualifies.

    The launch binding retains the created root across compression; Chats filters it
    before projecting its tip. Never infer thread ownership from a parent edge.
    Keep this opt-in: Family, active rosters and direct reads retain every child.
    """
    return """s.id NOT IN (
        SELECT child_session_id FROM work_launches
        WHERE launch_id GLOB 'thread:*' AND child_profile=?
          AND child_session_id IS NOT NULL AND length(trim(launcher_session_id))>0
    )""", [profile]


def validate_record(payload):
    required = {'launch_id', 'kind', 'launcher_profile', 'launcher_session_id', 'child_profile'}
    if (set(payload) - RECORD_FIELDS or not required <= set(payload)
            or any(not isinstance(payload[k], str) or (not payload[k] and not (
                k == 'launcher_session_id')) for k in required)
            or payload['kind'] not in KINDS
            or any(v is not None and not isinstance(v, str) for k, v in payload.items() if k != 'next_run_at')):
        raise ValueError('invalid launch')
    when = payload.get('next_run_at')
    if when is not None and (type(when) not in (float, int) or not math.isfinite(when)):
        raise ValueError('invalid next_run_at')


def record_launch(conn, **payload):
    validate_record(payload)
    payload = {key: payload.get(key) for key in sorted(RECORD_FIELDS)}
    payload['title'] = short_title(payload['title'])
    payload['batch_name'] = short_title(payload['batch_name'])
    row = conn.execute('SELECT * FROM work_launches WHERE launch_id=?', (payload['launch_id'],)).fetchone()
    if row is not None:
        if any(row[k] != v for k, v in payload.items() if k != 'next_run_at'):
            raise ValueError('launch identity conflict')
        resume_launch(conn, payload['launch_id'])
        return payload['launch_id']
    fields = list(payload) + ['created_at']
    conn.execute(f"INSERT INTO work_launches ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})",
                 [*payload.values(), time.time()])
    return payload['launch_id']


def resume_launch(conn, launch_id):
    conn.execute("UPDATE work_launches SET finished_at=NULL,terminal_cause=NULL "
                 "WHERE launch_id=? AND terminal_cause='owner_restart'", (launch_id,))


def bind_launch(conn, launch_id, *, child_session_id=None, backend_ref=None):
    row = conn.execute('SELECT * FROM work_launches WHERE launch_id=?', (launch_id,)).fetchone()
    if row is None:
        raise ValueError('unknown launch')
    for key, value in (('child_session_id', child_session_id), ('backend_ref', backend_ref)):
        if value is not None and (not isinstance(value, str) or not value):
            raise ValueError('launch binding conflict')
        if value is not None and row[key] not in (None, value):
            from .sessions import _expand_compression_lineage_ids
            if key != 'child_session_id' or row[key] not in _expand_compression_lineage_ids(conn, [value]):
                raise ValueError('launch binding conflict')
    conn.execute('UPDATE work_launches SET child_session_id=COALESCE(child_session_id,?), '
                 'backend_ref=COALESCE(backend_ref,?),bound_at=COALESCE(bound_at,?) WHERE launch_id=?',
                 (child_session_id, backend_ref, time.time(), launch_id))
    resume_launch(conn, launch_id)


def finish_launch(conn, launch_id, terminal_cause):
    if terminal_cause not in TERMINAL_CAUSES:
        raise ValueError('invalid terminal cause')
    conn.execute('UPDATE work_launches SET finished_at=COALESCE(finished_at,?),terminal_cause=? '
                 "WHERE launch_id=? AND (finished_at IS NULL OR (terminal_cause='unknown' AND ? != 'unknown'))",
                 (time.time(), terminal_cause, launch_id, terminal_cause))


@transactional_launch
def bind_run_session(conn, request, session_id):
    from gateway.session_cron import scheduler_execution_id
    from cron.launches import run_fields
    job = request.get('cron_job')
    if not job or job.get('creator_profile') is None:
        return
    eid = scheduler_execution_id(job['id'], request['request_id'])
    fields = run_fields(job, eid)
    if not conn.execute('SELECT 1 FROM work_launches WHERE launch_id=?', (fields['launch_id'],)).fetchone():
        record_launch(conn, **fields)
    bind_launch(conn, fields['launch_id'], child_session_id=session_id, backend_ref=eid)


def sync_job_launches(conn, jobs, removed_ids):
    from datetime import datetime
    schedules = []
    for job in jobs:
        lid = 'cron-job:' + job['id']
        if not conn.execute('SELECT 1 FROM work_launches WHERE launch_id=?', (lid,)).fetchone():
            record_launch(conn, launch_id=lid, kind='check_in', launcher_profile=job['creator_profile'],
                          launcher_session_id=job.get('creator_session_id') or '', child_profile=job['creator_profile'],
                          title=job.get('launch_title'), backend_ref=job['id'])
        schedules.append((datetime.fromisoformat(job['next_run_at']).timestamp() if job.get('next_run_at') else None, lid))
        if job.get('state') == 'completed':
            finish_launch(conn, lid, 'success')
    conn.executemany('UPDATE work_launches SET next_run_at=? WHERE launch_id=?', schedules)
    for jid in removed_ids:
        finish_launch(conn, 'cron-job:' + jid, 'user_stop')


def launch_write_patience(db) -> dict:
    """Launch metadata is best effort: never retry behind a foreign SQLite writer (patience 0), but
    queue behind this process's own writer mutex like any write. Before v0.23.2 that mutex wait was
    unbounded; upstream 4c5b875f69 made ``patience_s`` bound it too, which turned patience 0 into
    "drop the launch record whenever another thread is mid-write"."""
    return {"patience_s": 0, "mutex_patience_s": db._WRITE_PATIENCE_S}


def reserve_background(holder, *, parent_session_id, child_session_id, title, source, fallback_profile):
    from .sessions import _own_profile_name
    from .worker_lifecycle import insert_session_row_in_transaction

    lid = 'background:' + child_session_id

    def write(conn):
        parent = conn.execute('SELECT profile_name FROM sessions WHERE id=?', (parent_session_id,)).fetchone()
        profile = (parent[0] if parent else None) or fallback_profile or _own_profile_name(holder) or 'default'
        record_launch(conn, launch_id=lid, kind='background', launcher_profile=profile,
                      launcher_session_id=parent_session_id, child_profile=profile, title=title,
                      backend_ref=child_session_id)
        insert_session_row_in_transaction(holder, conn, child_session_id, source, profile_name=profile)
        bind_launch(conn, lid, child_session_id=child_session_id, backend_ref=child_session_id)

    holder._execute_write(write, **launch_write_patience(holder))
    return lid


def reserve_helper(holder, *, parent_session_id, child_session_id, metadata):
    from .sessions import _own_profile_name
    from .worker_lifecycle import insert_session_row_in_transaction

    def reserve(conn):
        parent = conn.execute("SELECT profile_name FROM sessions WHERE id=?", (parent_session_id,)).fetchone()
        profile = parent[0] if parent and parent[0] else _own_profile_name(holder)
        record_launch(conn, **metadata, kind="helper", launcher_profile=profile,
                      launcher_session_id=parent_session_id, child_profile=profile)
        insert_session_row_in_transaction(holder, conn, child_session_id, "subagent",
                                          model_config={"_delegate_from": parent_session_id},
                                          parent_session_id=parent_session_id, profile_name=profile)
        bind_launch(conn, metadata["launch_id"], child_session_id=child_session_id)

    holder._execute_write(reserve, **launch_write_patience(holder))


def sync_stored_launch_jobs(holder, jobs, removed_ids):
    return holder._execute_write(lambda conn: sync_job_launches(conn, jobs, removed_ids),
                               **launch_write_patience(holder))


def write_launch(holder, launch_id, *, kind, launcher_profile, launcher_session_id, child_profile,
                  parent_launch_id=None, batch_id=None, batch_name=None, title=None, backend_ref=None,
                  next_run_at=None):
    payload = dict(launch_id=launch_id, kind=kind, launcher_profile=launcher_profile,
                   launcher_session_id=launcher_session_id, child_profile=child_profile,
                   parent_launch_id=parent_launch_id, batch_id=batch_id, batch_name=batch_name,
                   title=title, backend_ref=backend_ref, next_run_at=next_run_at)
    return holder._execute_write(lambda conn: record_launch(conn, **payload), **launch_write_patience(holder))


def bind_stored_launch(holder, launch_id, *, child_session_id=None, backend_ref=None):
    return holder._execute_write(lambda conn: bind_launch(conn, launch_id,
                              child_session_id=child_session_id, backend_ref=backend_ref),
                               **launch_write_patience(holder))


def finish_stored_launch(holder, launch_id, terminal_cause):
    return holder._execute_write(lambda conn: finish_launch(conn, launch_id, terminal_cause),
                               **launch_write_patience(holder))


def schedule_launch(holder, launch_id, next_run_at):
    if next_run_at is not None and (type(next_run_at) not in (float, int) or not math.isfinite(next_run_at)):
        raise ValueError('invalid next_run_at')
    holder._execute_write(lambda conn: conn.execute('UPDATE work_launches SET next_run_at=? WHERE launch_id=?',
                                                  (next_run_at, launch_id)), **launch_write_patience(holder))




def worker_launch(db, conn, session_id, payload, *, operation):
    from persistence.core.errors import AuthorityRefusal
    try:
        profile = conn.execute('SELECT profile_name FROM sessions WHERE id=?', (session_id,)).fetchone()[0]
        from .sessions import _own_profile_name
        profile = profile or _own_profile_name(db) or 'default'
        from ...workers._runtime_workers import runtime_lineage
        scope = runtime_lineage(conn, session_id)
        if operation == 'record':
            validate_record(payload)
            shared_job = payload['kind'] == 'check_in' and conn.execute(
                "SELECT 1 FROM work_launches WHERE launch_id=? AND kind='check_in' AND child_profile=?",
                (payload['launch_id'], profile)).fetchone()
            if (payload['child_profile'] != profile or (not shared_job and (
                    payload['launcher_session_id'] not in scope or payload['launcher_profile'] != profile))):
                raise AuthorityRefusal('permission_denied')
            return {'value': record_launch(conn, **payload)}
        fields = {'bind': {'launch_id', 'child_session_id', 'backend_ref'},
                  'finish': {'launch_id', 'terminal_cause'}, 'schedule': {'launch_id', 'next_run_at'}}[operation]
        if set(payload) != fields or not isinstance(payload['launch_id'], str):
            raise ValueError('invalid launch fields')
        row = conn.execute('SELECT * FROM work_launches WHERE launch_id=?', (payload['launch_id'],)).fetchone()
        if row is None and operation == 'finish':
            finish_launch(conn, **payload)
            return {'value': None}
        shared_job = (row is not None and operation in {'schedule', 'finish'} and
                      row['kind'] == 'check_in' and row['child_profile'] == profile)
        if row is None or (not shared_job and not scope.intersection((row['launcher_session_id'], row['child_session_id']))):
            raise AuthorityRefusal('permission_denied')
        if operation == 'schedule':
            when = payload['next_run_at']
            if when is not None and (type(when) not in (float, int) or not math.isfinite(when)):
                raise ValueError('invalid next_run_at')
            conn.execute('UPDATE work_launches SET next_run_at=? WHERE launch_id=?', (when, payload['launch_id']))
        elif operation == 'bind':
            # Child reservation, not provenance, is the authority to bind another session.
            if payload['child_session_id'] not in (None, session_id, row['child_session_id']):
                raise AuthorityRefusal('permission_denied')
            bind_launch(conn, **payload)
        else:
            finish_launch(conn, **payload)
        return {'value': None}
    except AuthorityRefusal:
        raise
    except (ValueError, TypeError) as exc:
        raise AuthorityRefusal('invalid_params') from exc



def mutate_optional_worker_launch(db, *, epoch, execution_id, session_id, generation, operation, payload):
    from ...authority._runtime import _epoch, _worker_assignment
    from persistence.core.errors import AuthorityRefusal
    def write(conn):
        _epoch(conn, epoch)
        row = _worker_assignment(conn, execution_id, session_id, generation)
        if row['owner_epoch'] != epoch or row['status'] not in ('registered', 'running'):
            raise AuthorityRefusal('stale_generation')
        if operation == 'launch.sync':
            if set(payload) != {'jobs', 'removed_ids'}:
                raise AuthorityRefusal('invalid_params')
            for job in payload['jobs']:
                worker_launch(db, conn, session_id, dict(launch_id='cron-job:' + job['id'], kind='check_in',
                    launcher_profile=job['creator_profile'], launcher_session_id=job.get('creator_session_id') or '',
                    child_profile=job['creator_profile'], title=job.get('launch_title'), backend_ref=job['id']), operation='record')
            for jid in payload['removed_ids']:
                worker_launch(db, conn, session_id, dict(launch_id='cron-job:' + jid, terminal_cause='user_stop'), operation='finish')
            sync_job_launches(conn, payload['jobs'], [])
            return {'value': None}
        if operation not in {'launch.record', 'launch.bind', 'launch.finish', 'launch.schedule'}:
            raise AuthorityRefusal('invalid_params')
        return worker_launch(db, conn, session_id, payload, operation=operation.split('.')[1])
    return db._execute_write(write, **launch_write_patience(db))
