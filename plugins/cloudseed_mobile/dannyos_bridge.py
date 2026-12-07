"""Owner-private bridge for Ava iOS Inline DannyOS Task Pills.

Proxies validated, revision-checked status & due-date updates to the local
DannyOS API (`http://127.0.0.1:3000`). Never allows task deletion or arbitrary
URL path traversal.
"""
from __future__ import annotations

import json
import os
import re
from datetime import date
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
ISO_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
VALID_STATUSES = frozenset({"pending", "in_progress", "waiting", "done"})
DEFAULT_TIMEOUT_SECONDS = 3.0


class DannyOSBridgeError(Exception):
    def __init__(self, message: str, *, code: str = "invalid_request", status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _api_base() -> str:
    return (os.environ.get("DANNYOS_API_BASE") or "http://127.0.0.1:3000").rstrip("/")


def _default_opener():
    # Bypass system HTTP proxies for loopback DannyOS requests.
    return build_opener(ProxyHandler({}))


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
    except (URLError, TimeoutError, OSError):
        raise DannyOSBridgeError("DannyOS is temporarily unavailable", code="unavailable", status_code=502) from None
    except ValueError:
        raise DannyOSBridgeError("DannyOS returned invalid JSON", code="invalid_response", status_code=502) from None

    if not isinstance(parsed, dict) or parsed.get("success") is not True or not isinstance(parsed.get("data"), dict):
        raise DannyOSBridgeError("DannyOS returned an unexpected response", code="invalid_response", status_code=502)
    return parsed["data"]


def patch_task(
    task_id: Any,
    *,
    status: Any = None,
    due_date: Any = None,
    opener: Any = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    if not isinstance(task_id, str) or not UUID_RE.fullmatch(task_id.strip()):
        raise DannyOSBridgeError("task_id must be a valid UUID", code="invalid_task_id", status_code=400)
    clean_id = task_id.strip()

    patch_fields: dict[str, Any] = {}
    if status is not None:
        if not isinstance(status, str) or status not in VALID_STATUSES:
            raise DannyOSBridgeError("Invalid task status", code="invalid_status", status_code=400)
        patch_fields["status"] = status

    if due_date is not None:
        if not isinstance(due_date, str):
            raise DannyOSBridgeError("due_date must be YYYY-MM-DD or empty string", code="invalid_date", status_code=400)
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
    expected_updated_at = before.get("updated_at")
    if not expected_updated_at:
        raise DannyOSBridgeError("Task missing revision timestamp", code="missing_revision", status_code=409)

    payload = {
        **patch_fields,
        "expected_updated_at": expected_updated_at,
        "source": "ava_ios",
    }
    updated = _request_json("PATCH", f"/api/tasks/{clean_id}", payload, opener=opener, base_url=base_url)
    return {"ok": True, "task": updated}
