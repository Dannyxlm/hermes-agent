"""Launch reservation shares the transaction that creates a delegated session."""
from uuid import uuid4


def reserve_local_child(store, parent_session_id, metadata):
    from persistence.core.launches import optional_launch
    from persistence_assembly import Persistence
    from session_rules.session_ids import new_session_id

    if not isinstance(store, Persistence) or not isinstance(parent_session_id, str):
        return None
    child_sid = new_session_id()

    with optional_launch("delegate.reserve"):
        store.sessions.reserve_helper(
            parent_session_id=parent_session_id, child_session_id=child_sid, metadata=metadata,
        )
        return child_sid
    return None


def launch_metadata(*, batch_id=None, batch_name=None, title=None):
    from session_rules.launches import short_title
    return dict(launch_id=str(uuid4()), batch_id=batch_id or str(uuid4()),
                batch_name=short_title(batch_name), title=short_title(title))
