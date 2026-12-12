"""Reserve a detached background conversation without changing compression/branch lineage."""
from persistence.core.launches import best_effort


@best_effort
def reserve_background(db, parent_session_id, child_session_id, title, source='cli'):
    from hermes_state import SessionDB
    if db is None or not isinstance(parent_session_id, str):
        return None
    if isinstance(db, SessionDB):
        if db.read_only:
            return None
        # Borrow the caller's existing handle without closing it on return.
        db._enter()
        try:
            return reserve_background(db._store, parent_session_id, child_session_id, title, source)
        finally:
            db._leave()
    return db.sessions.reserve_background(
        parent_session_id=parent_session_id, child_session_id=child_session_id, title=title, source=source,
    )


@best_effort
def finish_background(db, launch_id, result=None, *, cause=None):
    if launch_id:
        if cause is None:
            from session_rules.launches import result_cause
            cause = result_cause(result)
        from hermes_state import SessionDB
        if isinstance(db, SessionDB):
            db.finish_launch(launch_id, cause)
        else:
            db.sessions.finish_launch(launch_id, cause)
