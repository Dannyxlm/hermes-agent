"""Sanitized presentation only; native account_usage owns HTTP and parsing."""
import base64
import json
import re
from datetime import datetime, timedelta, timezone, UTC
from agent.account_usage import _parse_dt

# A singleton login with no owner-set name carries its source as the label.
_SOURCE_NAMES = frozenset({'device_code', 'device-code'})


def _until(entry):
    if entry.last_status != 'exhausted':
        return None
    reset = _parse_dt(getattr(entry, 'last_error_reset_at', None))
    when = _parse_dt(getattr(entry, 'last_status_at', None))
    return reset or (when + timedelta(seconds=300 if str(entry.last_error_code) == '401' else 3600) if when else None)


def _entry_is_pool_exhausted(entry):
    until = _until(entry)
    return until is not None and datetime.now(UTC) < until


def _entry_pool_retry_after(entry):
    until = _until(entry)
    return until.isoformat().replace('+00:00', 'Z') if until else None


def _valid_display_label(value):
    """A saved key name such as "PRIMARY-ANT": short, plain, never an email or token."""
    if not isinstance(value, str) or not value.strip():
        return False
    if (len(value) > 40
            or re.search(r'sk-|Bearer|@|[\x00-\x1f\x7f-\x9f]|[A-Za-z0-9+/=_\-]{20,}', value, re.IGNORECASE)):
        return False
    return re.fullmatch(r'[A-Za-z0-9 ._()\-]+', value) is not None


def display_label(value, index):
    """The owner's saved key name, or ``Account N``. Saved labels are untrusted: emails, token
    fragments, provider errors and the bare login-source name (``device_code``) never show."""
    if _valid_display_label(value) and value.strip().casefold() not in _SOURCE_NAMES:
        return value
    return f'Account {index}'


def _safe_entry_label(entry, index):
    # Token claims are never read for display (owner decision 2026-10-05: key names only).
    return display_label(getattr(entry, 'label', None), index)


def _decode_jwt_claims_unverified(token):
    if not isinstance(token, str):
        return {}
    try:
        middle = token.split('.')[1]
        data = json.loads(base64.urlsafe_b64decode(middle + '=' * (-len(middle) % 4)))
        return data if isinstance(data, dict) else {}
    except (ValueError, IndexError, UnicodeError):
        return {}


def _serialize_account_usage_snapshot(snapshot):
    return {'windows': [
        {'label': w.label, 'used_percent': w.used_percent,
         'remaining_percent': max(0, min(100, 100-w.used_percent)) if w.used_percent is not None else None,
         'reset_at': w.reset_at.isoformat().replace('+00:00', 'Z') if w.reset_at else None,
         'detail': w.detail}
        for w in snapshot.windows
    ]}
