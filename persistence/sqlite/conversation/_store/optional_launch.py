"""Savepoints keep failed launch metadata out of a successful parent transaction."""

from contextlib import contextmanager
from functools import wraps

from persistence.core.launches import warn


@contextmanager
def optional_launch(operation, *, conn):
    saved = False
    try:
        if conn is not None:
            conn.execute('SAVEPOINT optional_launch')
            saved = True
        yield
        if saved:
            conn.execute('RELEASE SAVEPOINT optional_launch')
    except Exception as exc:
        warn(operation, exc)
        if conn is not None:
            # FULL, IOERR, NOMEM and INTERRUPT can abort the caller's entire transaction.
            if not conn.in_transaction:
                raise
            if saved:
                conn.execute('ROLLBACK TO SAVEPOINT optional_launch')
                conn.execute('RELEASE SAVEPOINT optional_launch')


def transactional_launch(fn):
    @wraps(fn)
    def wrapped(conn, *args, **kwargs):
        with optional_launch(fn.__qualname__, conn=conn):
            return fn(conn, *args, **kwargs)
        return None
    return wrapped
