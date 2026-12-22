"""Strict normalizers for per-job true/false/null overrides (``create_job`` / ``update_job``).

``None`` means "inherit the default"; anything but a real bool or None raises, because
``bool("false")`` is True and a coerced string would silently flip the override.
"""
from typing import Any, Optional


def normalize_catch_up(value: Any) -> Optional[bool]:
    """``catch_up``: True runs one catch-up for missed slots, False skips them, None = default."""
    if value is None or isinstance(value, bool):
        return value
    raise ValueError("catch_up must be true, false, or null (use the default).")


# ``wrap_response`` value: a private chat shows only the job's name above the report.
WRAP_TITLE = "title"


def normalize_wrap_response(value: Any) -> bool | str | None:
    """``wrap_response``: True wraps delivered output, False delivers it raw, None inherits the
    global ``cron.wrap_response``, ``"title"`` shows only the job name in a private chat."""
    if value is None or isinstance(value, bool) or value == WRAP_TITLE:
        return value
    raise ValueError(
        'wrap_response must be true, false, "title", or null (inherit cron.wrap_response).')
