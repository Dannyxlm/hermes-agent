"""Launch persistence for terminal process producers and their retained completion receipts."""
from persistence.core.launches import best_effort
from pathlib import Path


def fields(session):
    return {k: getattr(session, k) for k in ('batch_id', 'batch_name', 'title')}


def launch_record(session):
    """The launch row of this process, whoever writes it."""
    return {'launch_id': session.launch_id, 'kind': 'process', 'launcher_profile': session.launcher_profile,
            'launcher_session_id': session.launcher_session_id, 'child_profile': session.launcher_profile,
            **fields(session), 'backend_ref': session.id}


@best_effort
def record_process_launch(session):
    from hermes_state_launch_context import launch_writer
    with launch_writer() as db:
        db.record_launch(**launch_record(session))
        db.bind_launch(session.launch_id, backend_ref=session.id)
        if session.exited:
            finish_process_launch(session)


@best_effort
def finish_process_launch(session, cause=None):
    if not session.launch_id:
        return
    from agent.runtime_session_store import is_worker_process
    if cause is None:
        from session_rules.launches import process_cause
        with session._lock:
            # The signal receipt, not a raced reader exit, owns an in-progress kill's cause.
            if session._launch_pending_kills:
                return
            cause = process_cause(session)
    if is_worker_process():
        from hermes_state_launch_context import launch_writer
        with launch_writer() as db:
            db.finish_launch(session.launch_id, cause)
    else:
        from hermes_state_registry import acquire, release_or_close
        if not session.owner_profile_home:
            return
        db = acquire(Path(session.owner_profile_home) / 'state.db')
        try:
            db.finish_launch(session.launch_id, cause)
        finally:
            release_or_close(db)
