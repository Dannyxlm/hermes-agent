"""Typed terminal causes derived from execution receipts, never from activity descriptions."""
from .optional_launch import transactional_launch
import json
import time

from session_rules.launches import CONTINUATION_END_REASONS, RESTART_END_REASONS, result_cause


@transactional_launch
def finish_for_session(conn, session_id, terminal_cause, *, turn_only=False):
    _finish_for_session(conn, session_id, terminal_cause, turn_only=turn_only)


def _finish_for_session(conn, session_id, terminal_cause, *, turn_only=False):
    from ...workers._runtime_workers import runtime_lineage
    if conn.execute('SELECT 1 FROM work_launches LIMIT 1').fetchone() is None:
        return
    ids = runtime_lineage(conn, session_id)
    conn.execute("UPDATE work_launches SET finished_at=COALESCE(finished_at,?),terminal_cause=? WHERE "
                 "(finished_at IS NULL OR (terminal_cause='unknown' AND ? != 'unknown')) "
                 'AND child_session_id IN (SELECT value FROM json_each(?)) '
                 "AND (launch_id < 'thread:' OR launch_id >= 'thread;') "
                 "AND (?=0 OR kind NOT IN ('lane','teammate'))",
                 (time.time(), terminal_cause, terminal_cause, json.dumps(sorted(ids)), int(turn_only)))


@transactional_launch
def finish_on_end(conn, session_id, end_reason):
    if end_reason in CONTINUATION_END_REASONS:
        return
    cause = ('owner_restart' if end_reason in RESTART_END_REASONS else
             {'user_stop': 'user_stop', 'parent_stop': 'parent_stop', 'cron_complete': 'success',
              'cron_incomplete_no_output': 'error'}.get(end_reason, 'unknown'))
    if end_reason == 'cli_close':
        from ...authority._runtime import RESULT_PREFIX, load_result
        from ...workers._runtime_workers import runtime_lineage
        ids = runtime_lineage(conn, session_id)
        receipt = conn.execute(
            'SELECT a.status,a.outcome,m.value FROM session_admissions a LEFT JOIN state_meta m '
            'ON m.key=? || a.admission_id WHERE a.target_session_id IN (SELECT value FROM json_each(?)) '
            'ORDER BY a.seq DESC LIMIT 1', (RESULT_PREFIX, json.dumps(sorted(ids)))).fetchone()
        if receipt is not None and receipt['status'] == 'terminal':
            cause = result_cause(load_result(receipt['value']) if receipt['value'] else {}, outcome=receipt['outcome'])
    _finish_for_session(conn, session_id, cause)


@transactional_launch
def resume_for_session(conn, session_id):
    from ...workers._runtime_workers import runtime_lineage
    ids = runtime_lineage(conn, session_id)
    conn.execute("UPDATE work_launches SET finished_at=NULL,terminal_cause=NULL "
                 "WHERE child_session_id IN (SELECT value FROM json_each(?)) "
                 "AND kind IN ('lane','teammate') AND terminal_cause='owner_restart'",
                 (json.dumps(sorted(ids)),))
