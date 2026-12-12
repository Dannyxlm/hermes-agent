"""Owner-private bridge for Ava iOS Inline DannyOS Task Pills.

Proxies validated, revision-checked status & due-date updates to the local
DannyOS API (`http://127.0.0.1:3000`). Never allows task deletion or arbitrary
URL path traversal.
"""
from __future__ import annotations

import http.client
import json
import math
from pathlib import Path
from urllib.parse import urlparse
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


DEFAULT_DANNYOS_ENV_PATH = Path("/home/ubuntu/.config/cloudseed/services/dannyos-dashboard.env")
DEFAULT_DANNYOS_DATA_ROOT = Path("/home/ubuntu/.local/share/dannyos")
_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _read_env_key_from_file(env_path: Path, key: str) -> str:
    try:
        if env_path.is_symlink() or not env_path.is_file() or env_path.stat().st_size > 65536:
            return ""
        prefix = key + "="
        found = ""
        for line in env_path.read_text(encoding="utf-8-sig").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or not stripped.startswith(prefix):
                continue
            value = stripped[len(prefix):].strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            cleaned = value.strip()
            if cleaned:
                found = cleaned
        return found
    except (OSError, UnicodeError):
        return ""


def _resolve_location_write_token(explicit: str | None = None) -> str:
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    env_path = Path(os.environ.get("DANNYOS_SERVICE_ENV_PATH") or str(DEFAULT_DANNYOS_ENV_PATH))
    # Match DannyOS precedence: DANNYOS_CURRENT_LOCATION_TOKEN outranks legacy CURRENT_LOCATION_WRITE_TOKEN.
    for key in ("DANNYOS_CURRENT_LOCATION_TOKEN", "CURRENT_LOCATION_WRITE_TOKEN"):
        val = (os.environ.get(key) or "").strip()
        if val:
            return val
        val = _read_env_key_from_file(env_path, key)
        if val:
            return val
    return ""


def _assert_loopback(base_url: str) -> None:
    parsed = urlparse(base_url)
    if parsed.scheme != "http" or (parsed.hostname or "").lower() not in _ALLOWED_LOOPBACK_HOSTS:
        raise DannyOSBridgeError("DannyOS bridge requires loopback base URL", code="invalid_upstream", status_code=502)


def _finite_number(value: Any, *, field: str, lo: float | None = None, hi: float | None = None, required: bool = False) -> float | None:
    if value is None:
        if required:
            raise DannyOSBridgeError(f"{field} is required", code="invalid_location", status_code=400)
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DannyOSBridgeError(f"{field} must be a number", code="invalid_location", status_code=400)
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        raise DannyOSBridgeError(f"{field} out of range", code="invalid_location", status_code=400) from None
    if not math.isfinite(num):
        raise DannyOSBridgeError(f"{field} must be finite", code="invalid_location", status_code=400)
    if lo is not None and num < lo:
        raise DannyOSBridgeError(f"{field} out of range", code="invalid_location", status_code=400)
    if hi is not None and num > hi:
        raise DannyOSBridgeError(f"{field} out of range", code="invalid_location", status_code=400)
    return num


def _clean_opt_text(value: Any, max_len: int = 120) -> str | None:
    if value is None or not isinstance(value, str):
        return None
    cleaned = " ".join(value.split()).strip()
    return cleaned[:max_len] if cleaned else None


def _coarse_display_from_address(addr: Any) -> str | None:
    if not isinstance(addr, dict):
        return None
    parts = [
        cleaned
        for cleaned in (_clean_opt_text(addr.get("city"), 64), _clean_opt_text(addr.get("region"), 64))
        if cleaned
    ]
    if not parts:
        country = _clean_opt_text(addr.get("country"), 64)
        if country:
            parts = [country]
    return _clean_opt_text(", ".join(parts), 120) if parts else None


def update_location(
    body: dict[str, Any],
    *,
    opener: Any = None,
    base_url: str | None = None,
    token: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Validate and forward an owner-authenticated iPhone location pulse to loopback DannyOS."""
    if not isinstance(body, dict):
        raise DannyOSBridgeError("JSON object required", code="invalid_location", status_code=400)
    lat = _finite_number(body.get("latitude"), field="latitude", lo=-90.0, hi=90.0, required=True)
    lon = _finite_number(body.get("longitude"), field="longitude", lo=-180.0, hi=180.0, required=True)

    forward: dict[str, Any] = {
        "latitude": round(lat, 7),
        "longitude": round(lon, 7),
        "source": _clean_opt_text(body.get("source"), 60) or "ava_ios",
    }
    for num_field, lo, hi, drop_negative_sentinel in (
        ("accuracy_m", 0.0, 100000.0, False),
        ("altitude_m", -1000.0, 20000.0, False),
        ("speed_mps", -1.0, 500.0, True),
        ("heading_deg", -1.0, 360.0, True),
    ):
        val = _finite_number(body.get(num_field), field=num_field, lo=lo, hi=hi, required=False)
        if val is not None and (not drop_negative_sentinel or val >= 0.0):
            forward[num_field] = val
    for text_field, max_len in (
        ("captured_at", 48),
        ("label", 120),
        ("name", 80),
        ("city", 64),
        ("region", 64),
        ("postal_code", 24),
        ("country", 64),
    ):
        txt = _clean_opt_text(body.get(text_field), max_len)
        if txt is not None:
            forward[text_field] = txt

    base = (base_url or _api_base()).rstrip("/")
    _assert_loopback(base)
    write_token = _resolve_location_write_token(token)
    if not write_token:
        raise DannyOSBridgeError("Location write token unavailable", code="location_unconfigured", status_code=503)

    req = Request(
        f"{base}/api/location/current",
        data=json.dumps(forward).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {write_token}",
        },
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
        if exc.code in (401, 403):
            raise DannyOSBridgeError("DannyOS rejected location write credential", code="upstream_auth", status_code=502) from None
        if exc.code in (400, 422):
            msg = err_body.get("error") if isinstance(err_body, dict) and isinstance(err_body.get("error"), str) else f"DannyOS rejected location ({exc.code})"
            raise DannyOSBridgeError(msg, code="invalid_location", status_code=400) from None
        if exc.code == 503:
            raise DannyOSBridgeError("DannyOS location endpoint is not configured", code="location_unconfigured", status_code=503) from None
        raise DannyOSBridgeError("DannyOS returned an upstream error", code="upstream_error", status_code=502) from None
    except (URLError, TimeoutError, OSError, http.client.HTTPException):
        raise DannyOSBridgeError("DannyOS is temporarily unavailable", code="unavailable", status_code=502) from None
    except ValueError:
        raise DannyOSBridgeError("DannyOS returned invalid JSON", code="invalid_response", status_code=502) from None

    if not isinstance(parsed, dict) or parsed.get("success") is not True or not isinstance(parsed.get("data"), dict):
        raise DannyOSBridgeError("DannyOS returned an unexpected location response", code="invalid_response", status_code=502)
    data = parsed["data"]
    return {
        "ok": True,
        "updated_at": _clean_opt_text(data.get("updated_at"), 64),
        "captured_at": _clean_opt_text(data.get("captured_at"), 64),
        "source": _clean_opt_text(data.get("source"), 64),
        "coarse_display": _coarse_display_from_address(data.get("address")),
    }


def location_status(*, data_root: Path | None = None) -> dict[str, Any]:
    """Read privacy-safe coarse status of the latest stored location (no coordinates returned)."""
    root_dir = data_root or Path(
        os.environ.get("DANNYOS_DATA_ROOT")
        or os.environ.get("CLOUDSEED_DASHBOARD_DATA_DIR")
        or str(DEFAULT_DANNYOS_DATA_ROOT)
    )
    path = root_dir / "current-location.json"
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 200_000:
            return {"ok": True, "has_location": False}
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            return {"ok": True, "has_location": False}
        updated_at = _clean_opt_text(data.get("updated_at"), 64)
        captured_at = _clean_opt_text(data.get("captured_at"), 64)
        source = _clean_opt_text(data.get("source"), 64)
        coarse_display = _coarse_display_from_address(data.get("address"))
        has_coords = isinstance(data.get("coordinates"), dict) and data["coordinates"].get("latitude") is not None
        if not (updated_at or coarse_display or has_coords):
            return {"ok": True, "has_location": False}
        return {
            "ok": True,
            "has_location": True,
            "updated_at": updated_at,
            "captured_at": captured_at,
            "source": source,
            "coarse_display": coarse_display,
        }
    except (OSError, UnicodeError, ValueError, TypeError):
        return {"ok": True, "has_location": False}
