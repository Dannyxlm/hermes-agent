"""Finalize child launch observations through the owning local or worker session handle."""

from persistence.core.launches import best_effort
from session_rules.launches import result_cause


@best_effort
def finish_child(child, *, result=None, cause=None):
    lid, db = getattr(child, '_launch_id', None), getattr(child, '_session_db', None)
    if isinstance(lid, str) and lid and db is not None:
        terminal_cause = cause or result_cause(
            result, stop_cause=getattr(child, '_launch_stop_cause', None))
        from agent.runtime_session_store import call_off_event_loop
        finish = getattr(db, 'finish_launch', None)
        if not callable(finish):
            sessions = getattr(db, 'sessions', None)
            finish = getattr(sessions, 'finish_launch', None)
        if callable(finish):
            call_off_event_loop(finish, lid, terminal_cause)
