"""Bounded, redacted approval-diff previews and requester metadata (Opus 5.6 §0 #6).

All emitted fields (``tool_name``, ``change``, ``paths``, ``diff``, ``diff_truncated``,
``additions``, ``deletions``, ``reason``, ``requester``) are optional and additive so
older clients ignore them safely. Redaction is fail-closed: if redacting a diff raises,
the diff is omitted rather than sent raw.
"""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import os
import re
from pathlib import Path
from typing import Any, Callable

from agent.delegation_context import get_delegated_child_requester, is_delegated_child_context
from agent.redact import redact_approval_display

MAX_DIFF_LINES = 200
MAX_DIFF_BYTES = 16 * 1024
MAX_PATHS = 50
MAX_REASON_CHARS = 500
MAX_REQUESTER_FIELD_CHARS = 160
MAX_READ_PREVIEW_BYTES = 512 * 1024

_V4A_HEADER_RE = re.compile(
    r"^\*\*\*\s+(Update|Add|Delete|Move)\s+File:\s+(.+?)\s*$",
    re.MULTILINE,
)


def _display_path(raw: str, resolved: str | None = None) -> str:
    candidate = resolved or raw
    if not isinstance(candidate, str) or not candidate:
        return ""
    with contextlib.suppress(RuntimeError, OSError):
        home = str(Path.home())
        if candidate == home:
            return "~"
        if candidate.startswith(home + os.sep):
            return "~/" + candidate[len(home) + 1 :]
    return candidate


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _read_text_for_preview(
    resolved: str | None,
    file_ops: Any = None,
) -> tuple[bool, str | None]:
    """Read current file text (best-effort, bounded) for diff preview & TOCTOU fingerprinting.

    Returns ``(exists, content_or_none)``. ``(False, "")`` means the path does not exist yet;
    ``(True, None)`` means it exists (or could not be safely read as bounded UTF-8 text).
    """
    if not resolved:
        return False, None
    if file_ops is not None and hasattr(file_ops, "read_file_raw"):
        with contextlib.suppress(OSError, RuntimeError, ValueError, TypeError):
            res = file_ops.read_file_raw(resolved)
            err = getattr(res, "error", None)
            content = getattr(res, "content", None)
            if not err and isinstance(content, str):
                if len(content.encode("utf-8", "replace")) > MAX_READ_PREVIEW_BYTES:
                    return True, None
                return True, content
            if isinstance(err, str) and ("not found" in err.lower() or "no such file" in err.lower()):
                return False, ""
    try:
        path = Path(resolved)
        if not path.exists() and not path.is_symlink():
            return False, ""
        if not path.is_file():
            return True, None
        st = path.stat()
        if st.st_size > MAX_READ_PREVIEW_BYTES:
            return True, None
        return True, path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False, None


def _count_diff_changes(lines: list[str]) -> tuple[int, int]:
    additions = 0
    deletions = 0
    for line in lines:
        if line.startswith("+") and not line.startswith("+++"):
            additions += 1
        elif line.startswith("-") and not line.startswith("---"):
            deletions += 1
    return additions, deletions


def _cap_diff(raw_diff: str) -> tuple[str, bool]:
    """Cap *raw_diff* at MAX_DIFF_LINES and MAX_DIFF_BYTES (UTF-8), preserving line boundaries."""
    lines = raw_diff.splitlines(keepends=True)
    truncated = False
    if len(lines) > MAX_DIFF_LINES:
        lines = lines[:MAX_DIFF_LINES]
        truncated = True
    kept: list[str] = []
    used = 0
    for line in lines:
        encoded = line.encode("utf-8", "replace")
        if used + len(encoded) > MAX_DIFF_BYTES:
            truncated = True
            if not kept:
                clipped = encoded[:MAX_DIFF_BYTES].decode("utf-8", "ignore")
                if clipped:
                    kept.append(clipped)
            break
        kept.append(line)
        used += len(encoded)
    return "".join(kept), truncated


def _default_redactor(text: str) -> str:
    return redact_approval_display(text)


def finalize_diff(
    raw_diff: str,
    *,
    redactor: Callable[[str], str] | None = None,
) -> tuple[str | None, bool, int, int]:
    """Count additions/deletions, cap line/byte size, and redact fail-closed.

    Returns ``(redacted_diff_or_none, diff_truncated, additions, deletions)``.
    If redaction raises or returns non-str, omits the diff completely.
    """
    if not isinstance(raw_diff, str) or not raw_diff:
        return None, False, 0, 0
    all_lines = raw_diff.splitlines(keepends=True)
    additions, deletions = _count_diff_changes(all_lines)
    capped, truncated = _cap_diff(raw_diff)
    fn = redactor or _default_redactor
    try:
        redacted = fn(capped)
        if not isinstance(redacted, str):
            return None, False, 0, 0
    except Exception:  # health: allow BLE001 -- fail-closed: never leak unredacted diff on redactor error
        return None, False, 0, 0
    if len(redacted.encode("utf-8", "replace")) > MAX_DIFF_BYTES or len(redacted.splitlines()) > MAX_DIFF_LINES:
        redacted, extra_trunc = _cap_diff(redacted)
        truncated = truncated or extra_trunc
    return redacted, truncated, additions, deletions


def sanitize_requester(
    requester: Any,
    *,
    redactor: Callable[[str], str] | None = None,
) -> dict[str, str] | None:
    """Validate, bound, and redact optional ``requester`` metadata."""
    if not isinstance(requester, dict):
        return None
    fn = redactor or _default_redactor
    out: dict[str, str] = {}
    kind = requester.get("kind")
    if kind in ("agent", "subagent"):
        out["kind"] = kind
    for field in ("profile", "name", "task"):
        val = requester.get(field)
        if not isinstance(val, str):
            continue
        cleaned = " ".join(val.splitlines()).strip()
        if not cleaned:
            continue
        clipped = cleaned[:MAX_REQUESTER_FIELD_CHARS]
        try:
            redacted = fn(clipped)
            if isinstance(redacted, str) and redacted.strip():
                out[field] = redacted[:MAX_REQUESTER_FIELD_CHARS]
        except Exception:  # health: allow BLE001 -- fail-closed: omit field if redaction fails
            continue
    return out or None


def current_requester() -> dict[str, str] | None:
    """Return sanitized requester metadata when running inside a delegated subagent."""
    if not is_delegated_child_context():
        return None
    return sanitize_requester(get_delegated_child_requester())


def sanitize_approval_diff_fields(
    payload: dict[str, Any],
    *,
    redactor: Callable[[str], str] | None = None,
) -> None:
    """Redact and bound optional Opus 5.6 §0 #6 fields in-place on an approval payload.

    Fail-closed on diff redaction: if redaction fails, strips ``diff``, ``diff_truncated``,
    ``additions``, and ``deletions``.
    """
    fn = redactor or _default_redactor
    if "reason" in payload:
        raw_reason = payload.get("reason")
        if isinstance(raw_reason, str) and raw_reason.strip():
            try:
                redacted_reason = fn(raw_reason[:MAX_REASON_CHARS])
                if isinstance(redacted_reason, str) and redacted_reason.strip():
                    payload["reason"] = redacted_reason[:MAX_REASON_CHARS]
                else:
                    payload.pop("reason", None)
            except Exception:  # health: allow BLE001 -- fail-closed redaction
                payload.pop("reason", None)
        else:
            payload.pop("reason", None)

    if "paths" in payload:
        raw_paths = payload.get("paths")
        if isinstance(raw_paths, list):
            clean_paths: list[str] = []
            for p in raw_paths[:MAX_PATHS]:
                if not isinstance(p, str) or not p.strip():
                    continue
                try:
                    rp = fn(p)
                    if isinstance(rp, str) and rp.strip():
                        clean_paths.append(rp)
                except Exception:  # health: allow BLE001 -- fail-closed redaction
                    continue
            if clean_paths:
                payload["paths"] = clean_paths
            else:
                payload.pop("paths", None)
        else:
            payload.pop("paths", None)

    if "requester" in payload:
        sanitized_req = sanitize_requester(payload.get("requester"), redactor=fn)
        if sanitized_req is not None:
            payload["requester"] = sanitized_req
        else:
            payload.pop("requester", None)

    if "diff" in payload:
        raw_diff = payload.get("diff")
        if not isinstance(raw_diff, str) or not raw_diff:
            for key in ("diff", "diff_truncated", "additions", "deletions"):
                payload.pop(key, None)
        else:
            # Preserve caller-provided pre-truncation counts when present and valid.
            prior_truncated = bool(payload.get("diff_truncated", False))
            prior_add = payload.get("additions")
            prior_del = payload.get("deletions")
            redacted_diff, truncated, calc_add, calc_del = finalize_diff(raw_diff, redactor=fn)
            if redacted_diff is None:
                for key in ("diff", "diff_truncated", "additions", "deletions"):
                    payload.pop(key, None)
            else:
                payload["diff"] = redacted_diff
                payload["diff_truncated"] = bool(prior_truncated or truncated)
                payload["additions"] = prior_add if isinstance(prior_add, int) and prior_add >= 0 else calc_add
                payload["deletions"] = prior_del if isinstance(prior_del, int) and prior_del >= 0 else calc_del


def _unified_diff_text(old_content: str, new_content: str, display_path: str, *, exists: bool) -> str:
    return "".join(difflib.unified_diff(
        old_content.splitlines(keepends=True),
        new_content.splitlines(keepends=True),
        fromfile=f"a/{display_path}" if exists else "/dev/null",
        tofile=f"b/{display_path}",
    ))


def build_write_file_preview(
    path: str,
    content: str,
    *,
    resolved: str | None = None,
    file_ops: Any = None,
) -> tuple[dict[str, Any], dict[str, tuple[bool, str | None]]]:
    """Build bounded approval preview + TOCTOU fingerprint for ``write_file``."""
    display = _display_path(path, resolved)
    exists, old_content = _read_text_for_preview(resolved, file_ops)
    fingerprints: dict[str, tuple[bool, str | None]] = {}
    if resolved and (not exists or old_content is not None):
        fingerprints[resolved] = (exists, _sha256_text(old_content) if exists and old_content is not None else None)
    extra: dict[str, Any] = {
        "tool_name": "write_file",
        "change": "edit" if exists else "create",
        "paths": [display] if display else [],
    }
    if not exists or old_content is not None:
        raw_diff = _unified_diff_text(old_content or "", content, display or path, exists=exists)
        redacted, truncated, additions, deletions = finalize_diff(raw_diff)
        if redacted is not None:
            extra.update(diff=redacted, diff_truncated=truncated, additions=additions, deletions=deletions)
    if req := current_requester():
        extra["requester"] = req
    sanitize_approval_diff_fields(extra)
    return extra, fingerprints


def build_patch_replace_preview(
    path: str,
    old_string: str | None,
    new_string: str | None,
    replace_all: bool,
    *,
    resolved: str | None = None,
    file_ops: Any = None,
) -> tuple[dict[str, Any], dict[str, tuple[bool, str | None]]]:
    """Build bounded approval preview + TOCTOU fingerprint for ``patch`` replace mode."""
    display = _display_path(path, resolved)
    exists, old_content = _read_text_for_preview(resolved, file_ops)
    fingerprints: dict[str, tuple[bool, str | None]] = {}
    if resolved and (not exists or old_content is not None):
        fingerprints[resolved] = (exists, _sha256_text(old_content) if exists and old_content is not None else None)
    extra: dict[str, Any] = {
        "tool_name": "patch",
        "change": "edit" if exists else "create",
        "paths": [display] if display else [],
    }
    if exists and old_content is not None and isinstance(old_string, str) and isinstance(new_string, str):
        if old_string and old_string in old_content:
            proposed = (old_content.replace(old_string, new_string) if replace_all
                        else old_content.replace(old_string, new_string, 1))
            raw_diff = _unified_diff_text(old_content, proposed, display or path, exists=True)
            redacted, truncated, additions, deletions = finalize_diff(raw_diff)
            if redacted is not None:
                extra.update(diff=redacted, diff_truncated=truncated, additions=additions, deletions=deletions)
    if req := current_requester():
        extra["requester"] = req
    sanitize_approval_diff_fields(extra)
    return extra, fingerprints


def build_patch_v4a_preview(
    paths: list[str],
    patch_text: str,
    *,
    resolved_map: dict[str, str | None] | None = None,
    file_ops: Any = None,
) -> tuple[dict[str, Any], dict[str, tuple[bool, str | None]]]:
    """Build bounded approval preview + TOCTOU fingerprints for ``patch`` V4A mode."""
    resolved_map = resolved_map or {}
    ops = [m.group(1) for m in _V4A_HEADER_RE.finditer(patch_text or "")]
    if ops and all(op == "Add" for op in ops):
        change = "create"
    elif ops and all(op == "Delete" for op in ops):
        change = "delete"
    else:
        change = "edit"

    display_paths: list[str] = []
    fingerprints: dict[str, tuple[bool, str | None]] = {}
    for raw in paths[:MAX_PATHS]:
        resolved = resolved_map.get(raw)
        disp = _display_path(raw, resolved)
        if disp and disp not in display_paths:
            display_paths.append(disp)
        if resolved and resolved not in fingerprints:
            exists, old_content = _read_text_for_preview(resolved, file_ops)
            if not exists or old_content is not None:
                fingerprints[resolved] = (
                    exists,
                    _sha256_text(old_content) if exists and old_content is not None else None,
                )

    extra: dict[str, Any] = {
        "tool_name": "patch",
        "change": change,
        "paths": display_paths,
    }
    if isinstance(patch_text, str) and patch_text.strip():
        redacted, truncated, additions, deletions = finalize_diff(patch_text)
        if redacted is not None:
            extra.update(diff=redacted, diff_truncated=truncated, additions=additions, deletions=deletions)
    if req := current_requester():
        extra["requester"] = req
    sanitize_approval_diff_fields(extra)
    return extra, fingerprints


def verify_fingerprints(fingerprints: dict[str, tuple[bool, str | None]], file_ops: Any = None) -> bool:
    """Return True iff every fingerprinted target still matches what the user approved."""
    for resolved, (expected_exists, expected_hash) in fingerprints.items():
        exists, current_content = _read_text_for_preview(resolved, file_ops)
        if exists != expected_exists:
            return False
        if exists:
            if current_content is None or _sha256_text(current_content) != expected_hash:
                return False
    return True
