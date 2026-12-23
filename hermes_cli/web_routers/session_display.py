"""Opt-in transcript display projection; durable/provider replay data is never changed."""

import json
from typing import Any

from persistence.conversation.messages import is_preserved_whole_tool


# The default /messages route remains the complete inspection/export surface.
# Display clients opt in to these transcript and presentation fields so future
# model replay columns cannot silently multiply every phone history response.
_DISPLAY_FIELDS = frozenset({
    "id", "row_id", "message_uid", "session_id", "role", "content", "timestamp",
    "tool_calls", "tool_call_id", "tool_name", "tool_use_id", "name",
    "display_kind", "display_content", "display_metadata", "tool_call_labels",
    "reasoning", "reasoning_content", "display_reasoning", "reasoning_details",
    "attachments", "image_dimensions", "source", "_source", "_ts", "_turnTps", "token_count",
    "finish_reason", "effect_disposition", "platform_message_id", "message_id",
    "observed", "active", "compacted", "_compressed_summary",
    "context", "args", "args_text", "labels", "summary", "preview", "result",
    "result_text", "inline_diff", "tool_result_metadata", "duration_s", "status",
    "content_truncated", "content_bytes", "content_chars",
    "tool_calls_truncated", "_reasoning_chars", "reasoning_omitted",
})
_REASONING_FIELDS = frozenset({"type", "text", "summary", "thinking", "content"})
_PRESERVED_ARG_KEYS = frozenset({
    "path", "file_path", "filename", "destination", "target_path", "source_path",
    "cwd", "workdir", "directory", "url", "uri", "status", "ok", "success",
    "exit_code", "mode", "operation", "action", "tool_name", "name", "id",
    "task_id", "session_id",
})
_PRESERVED_LIST_KEYS = frozenset({"paths"})
_PRESERVED_MEDIA_MARKERS = ("MEDIA:", '"media"', '"screenshot_path"')


def _reasoning_display(value, *, serialized: bool = False):
    """Keep readable detail blocks, excluding signed/encrypted provider envelopes."""
    if isinstance(value, str):
        if not serialized:
            return value
        try:
            decoded = json.loads(value)
        except (ValueError, TypeError):
            return value
        return _reasoning_display(decoded) if isinstance(decoded, (list, dict)) else value
    if isinstance(value, list):
        return [projected for item in value if (projected := _reasoning_display(item)) is not None]
    if isinstance(value, dict):
        kind = value.get("type")
        if isinstance(kind, str) and kind in {"reasoning.encrypted", "redacted_thinking", "compaction"}:
            return None
        kept = {key: projected for key, item in value.items() if key in _REASONING_FIELDS
                and (projected := _reasoning_display(item)) is not None}
        return kept if kept else None
    return None


def _reasoning_text_chars(message: dict[str, Any]) -> int:
    """Measure primary readable reasoning characters without double-counting duplicates."""
    for field in ("reasoning", "reasoning_content", "display_reasoning"):
        value = message.get(field)
        if isinstance(value, str) and value.strip():
            return len(value)
    details = message.get("reasoning_details")
    if not details:
        return 0
    total = 0

    def _walk(node: Any) -> None:
        nonlocal total
        if isinstance(node, str):
            total += len(node)
        elif isinstance(node, list):
            for item in node:
                _walk(item)
        elif isinstance(node, dict):
            for key in ("text", "summary", "thinking", "content"):
                if key in node:
                    _walk(node[key])

    _walk(details)
    return total


def _cap_json_arg_value(value: Any, limit: int, *, parent_key: str = "") -> tuple[Any, bool]:
    """Recursively cap oversized string values inside JSON arguments while keeping valid JSON
    and preserving path/file/evidence fields whole."""
    if isinstance(value, str):
        if parent_key in _PRESERVED_ARG_KEYS or len(value) <= limit:
            return value, False
        return value[:limit], True
    if isinstance(value, dict):
        changed = False
        out: dict[str, Any] = {}
        for k, v in value.items():
            capped, item_changed = _cap_json_arg_value(v, limit, parent_key=k if isinstance(k, str) else "")
            out[k] = capped
            changed = changed or item_changed
        return out, changed
    if isinstance(value, list):
        if parent_key in _PRESERVED_LIST_KEYS:
            return value, False
        changed = False
        out_list: list[Any] = []
        for item in value:
            capped, item_changed = _cap_json_arg_value(item, limit, parent_key="")
            out_list.append(capped)
            changed = changed or item_changed
        return out_list, changed
    return value, False


def _slim_tool_call(tc: Any, *, limit: int, source_message_id: Any) -> tuple[Any, bool]:
    if not isinstance(tc, dict):
        return tc, False
    fn = tc.get("function")
    if isinstance(fn, dict):
        tool_name = str(fn.get("name") or tc.get("name") or "").strip()
        has_fn_args = "arguments" in fn
        raw_args = fn.get("arguments") if has_fn_args else tc.get("arguments")
    else:
        tool_name = str(tc.get("name") or "").strip()
        has_fn_args = False
        raw_args = tc.get("arguments")

    if is_preserved_whole_tool(tool_name):
        return tc, False

    if isinstance(raw_args, str):
        if len(raw_args) <= limit or any(marker in raw_args for marker in _PRESERVED_MEDIA_MARKERS):
            return tc, False
        try:
            parsed = json.loads(raw_args)
        except (ValueError, TypeError):
            # Never raw-slice non-JSON arguments.
            return tc, False
        if not isinstance(parsed, dict):
            return tc, False
        capped, changed = _cap_json_arg_value(parsed, limit)
        if not changed:
            return tc, False
        new_args: Any = json.dumps(capped, ensure_ascii=False, separators=(",", ":"))
        orig_chars = len(raw_args)
    elif isinstance(raw_args, dict):
        serialized = json.dumps(raw_args, ensure_ascii=False, separators=(",", ":"))
        if len(serialized) <= limit or any(marker in serialized for marker in _PRESERVED_MEDIA_MARKERS):
            return tc, False
        capped, changed = _cap_json_arg_value(raw_args, limit)
        if not changed:
            return tc, False
        new_args = capped
        orig_chars = len(serialized)
    else:
        return tc, False

    tc_copy = dict(tc)
    if has_fn_args and isinstance(fn, dict):
        fn_copy = dict(fn)
        fn_copy["arguments"] = new_args
        tc_copy["function"] = fn_copy
    else:
        tc_copy["arguments"] = new_args
    tc_copy["arguments_truncated"] = True
    tc_copy["arguments_chars"] = orig_chars
    if source_message_id is not None:
        tc_copy["source_message_id"] = source_message_id
    return tc_copy, True


def slim_display_messages(
    messages: list[dict[str, Any]],
    *,
    tool_arg_preview_chars: int | None = None,
    omit_reasoning: bool = False,
) -> list[dict[str, Any]]:
    """Apply opt-in slimming (valid-JSON per-field argument preview + reasoning omission)."""
    if tool_arg_preview_chars is None and not omit_reasoning:
        return messages
    out: list[dict[str, Any]] = []
    for message in messages:
        row = dict(message)
        if omit_reasoning:
            r_chars = _reasoning_text_chars(row)
            row.pop("reasoning", None)
            row.pop("reasoning_content", None)
            row.pop("display_reasoning", None)
            row.pop("reasoning_details", None)
            if r_chars > 0:
                row["_reasoning_chars"] = r_chars
                row["reasoning_omitted"] = True
        if tool_arg_preview_chars is not None and isinstance(row.get("tool_calls"), list):
            source_id = row.get("id") if row.get("id") is not None else row.get("row_id")
            any_truncated = False
            new_calls = []
            for tc in row["tool_calls"]:
                slimmed, changed = _slim_tool_call(tc, limit=tool_arg_preview_chars, source_message_id=source_id)
                new_calls.append(slimmed)
                any_truncated = any_truncated or changed
            if any_truncated:
                row["tool_calls"] = new_calls
                row["tool_calls_truncated"] = True
        out.append(row)
    return out


def project_display_rows(messages: list[dict]) -> list[dict]:
    rows = []
    for message in messages:
        row = {key: value for key, value in message.items() if key in _DISPLAY_FIELDS}
        if row.get("reasoning_details") is not None:
            row["reasoning_details"] = _reasoning_display(row["reasoning_details"], serialized=True)
        rows.append(row)
    return rows
