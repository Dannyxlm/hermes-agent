"""Bounded history suffix (Ava 3.23 F5) shared by REST /messages and RPC session.resume.

Reuses the native REST display projector (``_project_for_display`` + ``project_display_rows`` +
mobile field stripping) and the storage layer's single-transaction snapshot reader
(``store.messages.read_history_delta``). Never logs cursors and never suppresses scope refusals.
"""

from __future__ import annotations

import json
import re
import sqlite3
from itertools import pairwise
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from hermes_cli.read_plane_mode import is_read_plane_only, is_read_plane_wal_readonly_error
from persistence.conversation.messages import HistoryDeltaRequest, HistoryDeltaSnapshot
from persistence.core.errors import STORE_FAILURES
from persistence.core.identity import SessionId
from tui_gateway.event_replay import latest_seq, replay_epoch
from tui_gateway.session_stream_cut import publication_lock

MAX_DELTA_ROWS = 100
MAX_DELTA_BYTES = 256 * 1024
MAX_SQLITE_INT64 = (1 << 63) - 1
CURSOR_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)

_MOBILE_OMITTED_FIELDS = (
    "message_uid",
    "platform_message_id",
    "effect_disposition",
    "finish_reason",
    "token_count",
)
_SAFE_RESUME_STATUSES = frozenset({None, "idle", "resuming", "starting"})


class RestHistoryProofUnavailable(Exception):
    """Only the optional proof read failed; retry via the ordinary scoped page reader."""


def _is_positive_int64(value: Any) -> bool:
    return type(value) is int and 1 <= value <= MAX_SQLITE_INT64


def _is_nonneg_int64(value: Any) -> bool:
    return type(value) is int and 0 <= value <= MAX_SQLITE_INT64


def strip_mobile_display_fields(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Apply the phone display-page field stripping in place and return *messages*."""
    for message in messages:
        for field in _MOBILE_OMITTED_FIELDS:
            message.pop(field, None)
        has_reasoning = isinstance(message.get("reasoning"), str) and bool(message["reasoning"].strip())
        has_reasoning_content = (
            isinstance(message.get("reasoning_content"), str) and bool(message["reasoning_content"].strip())
        )
        if has_reasoning:
            message.pop("reasoning_content", None)
            message.pop("reasoning_details", None)
        elif has_reasoning_content:
            message.pop("reasoning_details", None)
    return messages


def project_mobile_display_rows(
    messages: list[dict[str, Any]],
    *,
    home: Optional[Path],
    tool_arg_preview_chars: Optional[int] = None,
    omit_reasoning: bool = False,
) -> list[dict[str, Any]]:
    """Exact REST mobile display projection (display_only=true, inline_images=false)."""
    from hermes_cli.web_routers.session_display import project_display_rows, slim_display_messages
    from hermes_cli.web_routers.sessions import _project_for_display

    projected = _project_for_display(messages, home=home, inline_images=False)
    projected = project_display_rows(projected)
    projected = strip_mobile_display_fields(projected)
    return slim_display_messages(
        projected,
        tool_arg_preview_chars=tool_arg_preview_chars,
        omit_reasoning=omit_reasoning,
    )


def resolve_reply_row_id(candidates: Sequence[Mapping[str, Any]]) -> Optional[int]:
    """Newest durably verified visible assistant reply row id, or None."""
    from agent.compaction_display import project_compaction_message_for_display
    from agent.turn_failure_copy import untyped_failed_turn_display_kind
    from session_rules.turns import flatten_message_text, is_compaction_summary_message

    for candidate in candidates:
        if candidate.get("oversized"):
            return None  # Cannot prove that a preceding row is the latest reply.
        row_id = candidate.get("id")
        if not _is_positive_int64(row_id):
            continue
        content = candidate.get("content")
        if not candidate.get("display_kind") and untyped_failed_turn_display_kind("assistant", content):
            continue
        if candidate.get("_compressed_summary") or is_compaction_summary_message(candidate):
            shown = project_compaction_message_for_display(dict(candidate))
            if shown is None:
                continue
            content = shown.get("content")
        if flatten_message_text(content).strip():
            return row_id
    return None


def serialized_rows_bytes(rows: Sequence[Mapping[str, Any]]) -> int:
    """Compact UTF-8 JSON size of *rows*, or MAX_DELTA_BYTES + 1 if unserializable."""
    try:
        return len(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except (TypeError, ValueError):
        return MAX_DELTA_BYTES + 1


def validate_rest_delta_params(
    *,
    after_row_id: Any,
    have_cursor: Any,
    return_cursor: Any,
    display_only: bool,
    effective_inline_images: bool,
    offset: int,
    order: Optional[str],
    limit: Optional[int],
) -> Optional[str]:
    """Return a client-safe 400 error message on invalid REST F5 params, else None."""
    if after_row_id is None and have_cursor is None and not return_cursor:
        return None
    if not isinstance(return_cursor, bool):
        return "return_cursor must be a boolean"
    if have_cursor is not None:
        if type(have_cursor) is not str or not CURSOR_RE.fullmatch(have_cursor):
            return "have_cursor must be 64 lowercase hex characters"
        if after_row_id is None:
            return "have_cursor requires after_row_id"
    if not display_only or effective_inline_images:
        return "history delta/cursor requires display_only=true and inline_images=false"
    if offset != 0:
        return "history delta/cursor requires offset=0"
    if limit == 0:
        return "history delta/cursor requires limit >= 1"
    if after_row_id is not None:
        if not _is_positive_int64(after_row_id):
            return "after_row_id must be a positive 64-bit integer"
        if order == "oldest":
            return "after_row_id is incompatible with order=oldest"
        return None
    latest_page = order == "latest" or (order is None and limit is None)
    if not latest_page:
        return "return_cursor requires latest page ordering"
    return None


def validate_rpc_delta_params(params: Mapping[str, Any]) -> Optional[str]:
    """Return a client-safe 4000 error message on invalid RPC F5 params, else None."""
    have_row_id = params.get("have_row_id")
    have_cursor = params.get("have_cursor")
    if have_row_id is None and have_cursor is None:
        return None
    if have_row_id is not None and not _is_nonneg_int64(have_row_id):
        return "have_row_id must be an integer in 0..9223372036854775807"
    if have_cursor is not None:
        if type(have_cursor) is not str or not CURSOR_RE.fullmatch(have_cursor):
            return "have_cursor must be 64 lowercase hex characters"
        if not _is_positive_int64(have_row_id):
            return "have_cursor requires positive have_row_id"
    return None


def _attach_delta_metadata(
    payload: dict[str, Any],
    snapshot: HistoryDeltaSnapshot,
    *,
    include_cursor: bool,
) -> None:
    if snapshot.delta_status is not None:
        payload["delta_status"] = snapshot.delta_status
    if _is_positive_int64(snapshot.tip_row_id):
        payload["tip_row_id"] = snapshot.tip_row_id
    reply_row_id = resolve_reply_row_id(snapshot.reply_candidates)
    if _is_positive_int64(reply_row_id):
        payload["reply_row_id"] = reply_row_id
    if include_cursor and isinstance(snapshot.history_cursor, str) and CURSOR_RE.fullmatch(snapshot.history_cursor):
        payload["history_cursor"] = snapshot.history_cursor


def read_rest_messages_delta(
    *,
    session_id: str,
    profile: Optional[str],
    profile_home: Path,
    serving_profile: str,
    limit: Optional[int],
    include_compacted: bool,
    after_row_id: Optional[int],
    have_cursor: Optional[str],
    with_db: Callable,
    resolve_session_id: Callable,
    history_session_id: Callable,
    tool_preview_chars: Optional[int] = None,
    tool_arg_preview_chars: Optional[int] = None,
    omit_reasoning: bool = False,
) -> Optional[dict[str, Any]]:
    """Read and render a baseline or bounded suffix on the caller's transcript worker."""
    effective_limit = 100 if limit is None else min(limit, 500)
    delta_row_cap = min(effective_limit, MAX_DELTA_ROWS)

    def _run_read(*, force_reset: bool) -> Optional[tuple[str, HistoryDeltaSnapshot]]:
        canonical_home = str(profile_home.resolve())

        def _read(store):
            sid = resolve_session_id(store, session_id)
            if not sid:
                return None
            sid, read_sid = history_session_id(store, sid, serving_profile)
            request = HistoryDeltaRequest(
                session_id=SessionId(read_sid),
                profile_home=canonical_home,
                after_row_id=after_row_id,
                have_cursor=have_cursor,
                max_delta_rows=delta_row_cap,
                baseline_limit=effective_limit,
                include_compacted=include_compacted,
                force_reset=force_reset,
                tool_preview_chars=tool_preview_chars,
            )
            try:
                snapshot = store.messages.read_history_delta(request)
            except (sqlite3.Error, *STORE_FAILURES) as exc:
                if is_read_plane_only() and is_read_plane_wal_readonly_error(exc):
                    # Do not downgrade a closed WAL to a cursorless baseline.
                    from fastapi import HTTPException

                    raise HTTPException(status_code=503, detail="History requires primary gateway") from exc
                raise RestHistoryProofUnavailable from None
            return (sid, snapshot) if snapshot.found else None

        return with_db(profile, _read, read_only=True)

    loaded = _run_read(force_reset=False)
    if loaded is None:
        return None
    sid, snapshot = loaded
    projected = project_mobile_display_rows(
        list(snapshot.rows),
        home=profile_home,
        tool_arg_preview_chars=tool_arg_preview_chars,
        omit_reasoning=omit_reasoning,
    )

    # Bounded payload size: never return a truncated append; fall back cleanly to a full reset page.
    if snapshot.delta_status == "append" and serialized_rows_bytes(projected) > MAX_DELTA_BYTES:
        reset_loaded = _run_read(force_reset=True)
        if reset_loaded is None:
            return None
        sid, snapshot = reset_loaded
        projected = project_mobile_display_rows(
            list(snapshot.rows),
            home=profile_home,
            tool_arg_preview_chars=tool_arg_preview_chars,
            omit_reasoning=omit_reasoning,
        )

    pagination: dict[str, int | str | None] = {
        "limit": effective_limit,
        "offset": 0,
        "order": "latest",
        "returned": len(projected),
    }
    if snapshot.delta_status != "append":
        pagination["has_more"] = snapshot.has_more
        pagination["next_cursor"] = snapshot.next_cursor.encode() if snapshot.next_cursor else None
    payload: dict[str, Any] = {
        "session_id": sid,
        "profile": serving_profile,
        "messages": projected,
        "pagination": pagination,
    }
    _attach_delta_metadata(payload, snapshot, include_cursor=True)
    return payload


def _stream_state_for_resume(result: Mapping[str, Any], session: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    snap = result.get("stream_snapshot")
    if isinstance(snap, Mapping):
        stream = snap.get("stream")
        return stream if isinstance(stream, Mapping) else None
    with publication_lock(session):
        stream = session.get("_published_stream")
        return dict(stream) if isinstance(stream, Mapping) else None


def _resume_publication(session_id: str, session: Mapping[str, Any]) -> tuple[str, int, Any, bool]:
    with publication_lock(session):
        return replay_epoch(), latest_seq(session_id), session.get("session_key"), bool(session.get("running"))


def _rpc_ambiguity_and_terminal_rows(
    result: Mapping[str, Any], session: dict[str, Any]
) -> tuple[bool, tuple[int, ...]]:
    """Detect live/non-owning ambiguity and extract a bounded, complete terminal receipt."""
    if (
        session.get("running")
        or result.get("running")
        or result.get("status") not in _SAFE_RESUME_STATUSES
        or session.get("_between_turns_compaction") is not None
        or session.get("_compute_host_completing")
        or session.get("_unsettled_local_queue")
        or result.get("inflight") is not None
        or result.get("auto_continue") is not None
        or session.get("seeded")
        or session.get("_branch_seed_persisted") is False
        or session.get("active_session_lease") is not None
    ):
        return True, ()

    info = result.get("info")
    if isinstance(info, Mapping):
        if info.get("owner_connected") is False or info.get("pending_submissions") or info.get("blocking_unknown"):
            return True, ()
        for receipt in info.get("queue_receipts") or ():
            if isinstance(receipt, Mapping) and receipt.get("status") != "terminal":
                return True, ()

    # Resume info already requested any actionable owner receipt. Repeating
    # that RPC here can block twice and opens a secondary writer just to read.
    # read_history_delta checks both admission and worker barriers in the same
    # snapshot as the suffix, including when the caller omits info.
    from tui_gateway.owner_forward import cached_blocking_unknown, pending_submissions

    if pending_submissions(session) or cached_blocking_unknown(session):
        return True, ()

    stream = _stream_state_for_resume(result, session)
    if stream is None:
        return False, ()
    terminal = stream.get("terminal")
    rows = _completed_terminal_rows(stream, terminal)
    return not rows, rows


def _completed_terminal_rows(stream: Mapping[str, Any], terminal: Any) -> tuple[int, ...]:
    if (not isinstance(terminal, Mapping) or terminal.get("status") != "complete"
            or stream.get("status") != "complete" or terminal.get("partial")):
        return ()
    receipt = terminal.get("persisted_turn")
    if not isinstance(receipt, Mapping) or receipt.get("complete") is not True:
        return ()
    rows = receipt.get("row_ids")
    final_id, user_id = receipt.get("final_assistant_row_id"), receipt.get("user_row_id")
    if (not isinstance(rows, list) or not 2 <= len(rows) <= MAX_DELTA_ROWS
            or not all(_is_positive_int64(rid) for rid in rows)
            or any(a >= b for a, b in pairwise(rows))
            or not _is_positive_int64(final_id) or rows[-1] != final_id
            or not _is_positive_int64(user_id) or rows[0] != user_id
            or receipt.get("user_row_ids", [user_id]) != [user_id]):
        return ()
    return tuple(rows)


def _resolve_rpc_target_scope(
    result: Mapping[str, Any],
    params: Mapping[str, Any],
    session: Mapping[str, Any],
    *,
    default_home: Path,
) -> Optional[tuple[Path, str]]:
    """Return ``(resolved_profile_home, resolved_session_id)`` or None on any scope mismatch."""
    effective_home = Path(session.get("profile_home") or default_home).resolve()
    requested_profile = (params.get("profile") or "").strip() if isinstance(params.get("profile"), str) else ""
    if requested_profile:
        from hermes_cli.profiles import get_profile_dir

        try:
            if Path(get_profile_dir(requested_profile)).resolve() != effective_home:
                return None
        except ValueError:
            return None
    resolved_sid = session.get("session_key") or result.get("stored_session_id") or result.get("resumed")
    if not isinstance(resolved_sid, str) or not resolved_sid:
        return None
    stored_sid = result.get("stored_session_id")
    if isinstance(stored_sid, str) and stored_sid and stored_sid != resolved_sid:
        return None
    return effective_home, resolved_sid


def apply_rpc_resume_delta(
    result: dict[str, Any],
    params: Mapping[str, Any],
    session: Optional[dict[str, Any]],
    *,
    default_home: Path,
) -> None:
    """Attach bounded F5 delta/metadata to a successful ``session.resume`` result in place."""
    have_row_id = params.get("have_row_id")
    if have_row_id is None:
        return
    if session is None:
        result["delta_status"] = "reset"
        return
    target_scope = _resolve_rpc_target_scope(result, params, session, default_home=default_home)
    if target_scope is None:
        result["delta_status"] = "reset"
        return
    effective_home, resolved_sid = target_scope
    db_path = effective_home / "state.db"
    if not db_path.is_file():
        result["delta_status"] = "reset"
        return

    runtime_id = result["session_id"]
    publication = _resume_publication(runtime_id, session)
    ambiguous, terminal_rows = _rpc_ambiguity_and_terminal_rows(result, session)
    cut = result.get("stream_snapshot")
    if cut is not None and (cut.get("epoch"), cut.get("baseline_seq")) != publication[:2]:
        ambiguous = True
    have_cursor = params.get("have_cursor")
    try:
        from persistence_assembly import open_persistence_reader

        with open_persistence_reader(db_path) as store:
            read_delta = getattr(store.messages, "read_history_delta", None)
            if read_delta is None:
                result["delta_status"] = "reset"
                return
            snapshot = read_delta(
                HistoryDeltaRequest(
                    session_id=SessionId(resolved_sid),
                    profile_home=str(effective_home),
                    after_row_id=have_row_id,
                    have_cursor=have_cursor,
                    max_delta_rows=MAX_DELTA_ROWS,
                    baseline_limit=None,
                    include_compacted=True,
                    force_reset=ambiguous,
                    terminal_row_ids=terminal_rows,
                )
            )
    except (OSError, RuntimeError, ValueError, sqlite3.Error, *STORE_FAILURES):
        result["delta_status"] = "reset"
        return

    if not snapshot.found:
        result["delta_status"] = "reset"
        return

    if snapshot.delta_status == "append" and not ambiguous:
        try:
            projected = project_mobile_display_rows(list(snapshot.rows), home=effective_home)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError):
            projected = None
        if (
            projected is not None
            and serialized_rows_bytes(projected) <= MAX_DELTA_BYTES
            and isinstance(snapshot.history_cursor, str)
            and CURSOR_RE.fullmatch(snapshot.history_cursor)
            and _resume_publication(runtime_id, session) == publication
        ):
            _attach_delta_metadata(result, snapshot, include_cursor=True)
            result["delta_status"] = "append"
            result["delta_rows"] = projected
            if result.get("status") == "starting":
                # Legacy snapshot status is agent construction, not turn execution. For this
                # proven quiet resume, use the native client's existing resuming status.
                result["status"] = "resuming"
            return

    # Explicit reset: omit delta_rows and history_cursor, retain durable tip/reply metadata.
    _attach_delta_metadata(result, snapshot, include_cursor=False)
    result["delta_status"] = "reset"
