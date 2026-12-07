"""Owner-private bridge for Ava iOS Inline DannyOS Task Pills.

Proxies validated, revision-checked status & due-date updates to the local
DannyOS API (`http://127.0.0.1:3000`). Never allows task deletion or arbitrary
URL path traversal.
"""
from __future__ import annotations

import http.client
import json
import os
import re
from datetime import date, datetime
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
ISO_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# Must match dannyos-dashboard `routes/tasks.js` (`['pending', 'in_progress', 'blocked', 'paused', 'done']`).
VALID_STATUSES = frozenset({"pending", "in_progress", "blocked", "paused", "done"})
DEFAULT_TIMEOUT_SECONDS = 3.0
_UNSET: Any = object()


class DannyOSBridgeError(Exception):
    def __init__(self, message: str, *, code: str = "invalid_request", status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise DannyOSBridgeError("Unexpected redirect from DannyOS", code="upstream_error", status_code=502)


def _api_base() -> str:
    return (os.environ.get("DANNYOS_API_BASE") or "http://127.0.0.1:3000").rstrip("/")


def _default_opener():
    # Bypass system HTTP proxies and block redirects for loopback DannyOS requests.
    return build_opener(ProxyHandler({}), _NoRedirectHandler())


def _normalize_due_date(value: Any) -> str | None:
    """Normalize Postgres DATE timestamps (e.g. `2026-11-24T05:00:00.000Z`) to `YYYY-MM-DD`."""
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    if not trimmed:
        return None
    if ISO_DAY_RE.fullmatch(trimmed):
        return trimmed
    try:
        parsed = datetime.fromisoformat(trimmed)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone()
        return parsed.date().isoformat()
    except ValueError:
        return trimmed[:10] if len(trimmed) >= 10 and ISO_DAY_RE.fullmatch(trimmed[:10]) else trimmed


def _normalize_task_response(task: dict[str, Any]) -> dict[str, Any]:
    out = dict(task)
    if "due_date" in out:
        out["due_date"] = _normalize_due_date(out.get("due_date"))
    return out


def _request_json(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    opener: Any = None,
    base_url: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    base = (base_url or _api_base()).rstrip("/")
    url = f"{base}{path}"
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = Request(
        url,
        data=body,
        method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    client = opener or _default_opener()
    try:
        with client.open(req, timeout=timeout) as resp:
            parsed = json.load(resp)
    except DannyOSBridgeError:
        raise
    except HTTPError as exc:
        try:
            err_body = json.load(exc)
        except Exception:
            err_body = {}
        finally:
            exc.close()
        if exc.code == 404:
            raise DannyOSBridgeError("Task not found", code="not_found", status_code=404) from None
        if exc.code == 409:
            raise DannyOSBridgeError("Task changed concurrently", code="conflict", status_code=409) from None
        if 400 <= exc.code < 500:
            msg = err_body.get("error") if isinstance(err_body, dict) and isinstance(err_body.get("error"), str) else f"DannyOS rejected request ({exc.code})"
            raise DannyOSBridgeError(msg, code="invalid_request", status_code=400) from None
        raise DannyOSBridgeError("DannyOS returned an upstream error", code="upstream_error", status_code=502) from None
    except (URLError, TimeoutError, OSError, http.client.HTTPException):
        raise DannyOSBridgeError("DannyOS is temporarily unavailable", code="unavailable", status_code=502) from None
    except ValueError:
        raise DannyOSBridgeError("DannyOS returned invalid JSON", code="invalid_response", status_code=502) from None

    if not isinstance(parsed, dict) or parsed.get("success") is not True or not isinstance(parsed.get("data"), dict):
        raise DannyOSBridgeError("DannyOS returned an unexpected response", code="invalid_response", status_code=502)
    return parsed["data"]


def patch_task(
    task_id: Any,
    *,
    status: Any = _UNSET,
    due_date: Any = _UNSET,
    expected_updated_at: Any = _UNSET,
    opener: Any = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    if not isinstance(task_id, str) or not UUID_RE.fullmatch(task_id.strip()):
        raise DannyOSBridgeError("task_id must be a valid UUID", code="invalid_task_id", status_code=400)
    clean_id = task_id.strip()

    patch_fields: dict[str, Any] = {}
    if status is not _UNSET and status is not None:
        if not isinstance(status, str) or status not in VALID_STATUSES:
            raise DannyOSBridgeError("Invalid task status", code="invalid_status", status_code=400)
        patch_fields["status"] = status

    if due_date is not _UNSET:
        if due_date is None:
            patch_fields["due_date"] = None
        elif not isinstance(due_date, str):
            raise DannyOSBridgeError("due_date must be YYYY-MM-DD, empty string, or null", code="invalid_date", status_code=400)
        else:
            trimmed_due = due_date.strip()
            if trimmed_due == "":
                patch_fields["due_date"] = None
            else:
                if not ISO_DAY_RE.fullmatch(trimmed_due):
                    raise DannyOSBridgeError("due_date must be YYYY-MM-DD", code="invalid_date", status_code=400)
                try:
                    date.fromisoformat(trimmed_due)
                except ValueError:
                    raise DannyOSBridgeError("due_date must be a valid calendar date", code="invalid_date", status_code=400) from None
                patch_fields["due_date"] = trimmed_due

    if not patch_fields:
        raise DannyOSBridgeError("Provide status and/or due_date", code="empty_patch", status_code=400)

    before = _request_json("GET", f"/api/tasks/{clean_id}", opener=opener, base_url=base_url)
    revision = (
        expected_updated_at.strip()
        if expected_updated_at is not _UNSET and isinstance(expected_updated_at, str) and expected_updated_at.strip()
        else before.get("updated_at")
    )
    if not revision:
        raise DannyOSBridgeError("Task missing revision timestamp", code="missing_revision", status_code=409)

    payload = {
        **patch_fields,
        "expected_updated_at": revision,
        "source": "ava_ios",
    }
    updated = _request_json("PATCH", f"/api/tasks/{clean_id}", payload, opener=opener, base_url=base_url)
    return {
        "ok": True,
        "task": _normalize_task_response(updated),
        "previous": {
            "status": before.get("status"),
            "due_date": _normalize_due_date(before.get("due_date")),
            "focus_rank": before.get("focus_rank"),
        },
    }
