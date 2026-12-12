"""Launch observations cannot participate in the work's success or failure."""
import logging
import threading
import time
from contextlib import contextmanager
from functools import wraps

logger = logging.getLogger('hermes_state_optional_launch')
_warnings = {}
_warning_lock = threading.Lock()


def warning_due(operation):
    now = time.monotonic()
    with _warning_lock:
        if now - _warnings.get(operation, float('-inf')) < 60:
            return False
        _warnings[operation] = now
    return True


def warn(operation, exc):
    if warning_due(operation):
        logger.warning('Optional launch metadata skipped (%s): %s', operation, type(exc).__name__, exc_info=exc)


@contextmanager
def optional_launch(operation):
    """A failed observation outside a database transaction cannot abort the work."""
    try:
        yield
    except Exception as exc:
        if warning_due(operation):
            logger.warning('Optional launch metadata skipped (%s): %s', operation, type(exc).__name__, exc_info=True)


def best_effort(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with optional_launch(fn.__qualname__):
            return fn(*args, **kwargs)
        return None
    return wrapped
