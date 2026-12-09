"""Existing canonical Bot Chats for native clients; no creation or migration authority."""

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()
method = _registry.method
_MOBILE_METHODS = (
    "mobile.capabilities", "mobile.bots", "mobile.open", "mobile.snapshot",
    "mobile.submit", "mobile.stop", "mobile.approval.respond", "mobile.clarify.respond",
    "team_room.list", "team_room.get",
)


def _mobile_handler(name):
    def decorate(fn):
        def handle(rid, params):
            import sqlite3
            try:
                return fn(rid, params)
            except (ValueError, FileNotFoundError):
                return _err(rid, 4400, "invalid mobile scope or unavailable canonical Bot Chat")
            except (sqlite3.Error, RuntimeError):
                return _err(rid, 4401, "canonical state unavailable; reconnect and reopen Bot Chat")
        return method(name)(handle)
    return decorate


def _mobile_string(params, name):
    value = params.get(name)
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 256:
        raise ValueError(name)
    return value


def _mobile_limit(params, name="limit", default=50, maximum=100, minimum=1):
    value = params.get(name, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(name)
    return value


def _mobile_profile(params):
    from hermes_cli.profiles import get_profile_dir, profile_exists, validate_profile_name
    name = _mobile_string(params, "profile")
    validate_profile_name(name)
    home = Path(get_profile_dir(name))
    if not profile_exists(name) or not home.is_dir():
        raise FileNotFoundError(name)
    return name, home


def _mobile_canonical_identity(db, root_id=None):
    """Reject duplicate registry rows and retired chats; never resurrect them during reads."""
    from persistence.conversation.sessions import CANONICAL_BOT_CHAT_TITLE
    from persistence.sqlite.conversation._store.compression import _compression_lineage_on
    from persistence.sqlite.conversation._store.timeline import _snapshot

    with _snapshot(db) as conn:
        rows = conn.execute("SELECT * FROM sessions WHERE title = ? LIMIT 2", (CANONICAL_BOT_CHAT_TITLE,)).fetchall()
        if len(rows) != 1:
            raise ValueError("canonical absent or ambiguous")
        root = dict(rows[0])
        if root.get("archived") or _denied_source(root):
            raise ValueError("canonical unavailable")
        if root_id is not None and root["id"] != root_id:
            raise ValueError("canonical identity mismatch")
        chain = _compression_lineage_on(db, conn, root["id"])
        if not chain or chain[0] != root["id"]:
            raise ValueError("canonical root is not a compression root")
        tip = dict(conn.execute("SELECT * FROM sessions WHERE id = ?", (chain[-1],)).fetchone() or {})
        if not tip or tip.get("archived") or _denied_source(tip):
            raise ValueError("canonical tip unavailable")
        return root, tip, chain


def _mobile_read_db(home):
    from persistence.sqlite._holder import StoreHolder
    from persistence.sqlite._state.common import stat_db_file_identity
    from tui_gateway.mobile_history_cache import history_pages
    path = home / "state.db"
    history_pages.invalidate_replaced(path)
    if not path.is_file():
        raise FileNotFoundError("profile state unavailable")
    identity = stat_db_file_identity(path)
    db = StoreHolder(path, read_only=True)
    if stat_db_file_identity(path) != identity:
        db.close()
        raise RuntimeError("profile state replaced during open")
    return db


def _mobile_scope(params):
    """Validate the exact runtime object and current peer, then its current profile/root."""
    profile, home = _mobile_profile(params)
    root_id = _mobile_string(params, "canonical_root_id")
    sid = _mobile_string(params, "session_id")
    session = _sessions.get(sid)
    if not session or not _session_transport_contains(session, current_transport()):
        raise ValueError("runtime is not attached to this connection")
    actual_home = Path(session.get("profile_home") or _hermes_home).resolve()
    if actual_home != home.resolve():
        raise ValueError("runtime profile mismatch")
    with _mobile_read_db(home) as db:
        root, tip, chain = _mobile_canonical_identity(db, root_id)
    if session.get("session_key") != tip["id"]:
        raise ValueError("runtime changed; reopen canonical chat")
    # The approval registry is keyed by durable ID. Ambiguous cross-profile IDs cannot answer it.
    for other in list(_sessions.values()):
        if (other is not session and other.get("session_key") == session.get("session_key")
                and Path(other.get("profile_home") or _hermes_home).resolve() != home.resolve()):
            raise ValueError("durable request scope is ambiguous")
    return profile, home, sid, session, root, tip, chain


@_mobile_handler("mobile.capabilities")
def _(rid, params):
    from .human_input import HUMAN_METHODS, SECURE_METHODS
    return _ok(rid, {"protocol_version": 1, "family": {"protocol_version": 1}, "methods": list(_MOBILE_METHODS),
        "human_input": {"protocol_version": 1, "methods": sorted(HUMAN_METHODS),
                        "secure_methods": sorted(SECURE_METHODS),
                        "destinations": ["chat", "bot", "connection"],
                        "rest_requires_owner_plugin": True, "receipt_scope": "process_bounded"},
        "features": ["strict_canonical_open", "bounded_history", "scoped_interactions",
                     "queued_submit", "snapshot_reconciliation", "ordinary_session_push",
                     "ordinary_session_live_activity", "native_widget_snapshot_capability",
                     "atomic_stream_snapshot", "rich_stream_snapshot", "display_history", "chunked_recovery",
                     "video_upload", "session_change_cursor", "inbox_silent_push", "push_alert_policy",
                     "push_to_start", "activity_content_v2", "prompt_origin", "attachment_operations",
                     "read_through", "cards", "location_pulse"],
        "feature_versions": {"rich_stream_snapshot": 1, "inbox_summaries": 2, "widget_inbox": 1,
                             "display_history": 1, "chunked_recovery": 1, "video_upload": 1,
                             "session_change_cursor": 1, "inbox_silent_push": 1,
                             "activity_content": 2, "push_alert_policy": 1, "push_to_start": 1,
                             "artifact_versions": 1, "attachment_operations": 1, "scoped_approval_response": 1,
                             "cards": 1, "location_pulse": 1},
        "max_history_limit": 100, "max_roster_limit": 100, "video_upload": _video_upload_limits()})


def _video_upload_limits():
    from tui_gateway import media_uploads
    return media_uploads.limits()


@_mobile_handler("mobile.bots")
def _(rid, params):
    import sqlite3
    from hermes_cli.profiles import list_profiles
    limit = _mobile_limit(params)
    offset = _mobile_limit(params, "offset", 0, 100000, 0)
    from tui_gateway.profile_roster_cache import cached_mobile_bot_canonical, cached_ui_meta_fields
    profiles = list_profiles(lazy_skill_count=True, include_liveness=False, include_aliases=False)
    live_by_profile_and_session = {}
    for session in list(_sessions.values()):
        identity = (Path(session.get("profile_home") or _hermes_home).resolve(), session.get("session_key"))
        live_by_profile_and_session.setdefault(identity, session)
    out = []
    for profile in profiles[offset:offset + limit]:
        home = Path(profile.path)
        def _read_ui_meta(h=home):
            raw_meta = _read_profile_yaml(h)
            ui_meta, revisions = raw_meta.get("ui_meta"), raw_meta.get("_ui_meta_revisions")
            fields = {"ui_meta_revisions":
                      _try(lambda: _clean_revisions(revisions), {}) if isinstance(revisions, dict) else {}}
            if isinstance(ui_meta, dict) and ui_meta:
                fields["ui_meta"] = json.loads(json.dumps(ui_meta, default=_yaml_scalar_to_json))
            return fields
        raw = cached_ui_meta_fields(home, _read_ui_meta).get("ui_meta", {})
        meta = raw.get("hermes-bots", {}) if isinstance(raw, dict) else {}
        meta = meta if isinstance(meta, dict) else {}
        safe_meta = {key: value[:maximum] for key, maximum in (
            ("title", 160), ("description", 500), ("color", 64), ("shape", 120), ("emoji", 32))
            if isinstance(value := meta.get(key), str)}
        row = {"profile": profile.name, "display_name": str(profile.display_name or "")[:160],
               "description": str(profile.description or "")[:500], "title": safe_meta.get("title", ""),
               "ui_meta": {"hermes-bots": safe_meta}, "canonical_session": None,
               "has_avatar": any((home / "assets" / f"avatar.{ext}").is_file() for ext in ("png", "jpg", "webp")),
               "working": None}
        def _read_canonical(h=home):
            try:
                with _mobile_read_db(h) as db:
                    root, tip, _chain = _mobile_canonical_identity(db)
                    preview, preview_role = _latest_message_preview_and_role(db, tip["id"])
                    return {"canonical_session": {"id": root["id"], "resolved_id": tip["id"],
                        "preview": preview, "preview_role": preview_role,
                        "last_active": tip.get("last_activity_at") or tip.get("started_at") or 0,
                        "message_count": tip.get("message_count") or 0}}
            except (ValueError, FileNotFoundError):
                return {"unavailable_reason": "canonical_unavailable"}
        try:
            canonical_fields = cached_mobile_bot_canonical(home, _read_canonical)
            if "canonical_session" in canonical_fields:
                row["canonical_session"] = canonical_fields["canonical_session"]
                live = live_by_profile_and_session.get((home.resolve(), canonical_fields["canonical_session"]["resolved_id"]))
                if live is not None:
                    row["working"] = bool(live.get("running"))
            else:
                row["unavailable_reason"] = canonical_fields.get("unavailable_reason", "canonical_unavailable")
        except (ValueError, FileNotFoundError, sqlite3.Error, RuntimeError):
            row["unavailable_reason"] = "canonical_unavailable"
        out.append(row)
    return _ok(rid, {"bots": out, "next_offset": offset + limit if offset + limit < len(profiles) else None})


def _mobile_history_page(db, tip_id, chain, params):
    """Bounded output, canonical generation dedupe in SQLite; cursor is logical first-row ID.

    SQLite may scan the lineage to deduplicate, but Python never materializes an unbounded transcript.
    The chosen durable row can change after compaction; logical ordering and pagination stay stable.
    Unchanged polls reuse bounded row pages; every database commit invalidates that reuse.
    """
    from persistence.sqlite.conversation._store.messages import (
        _decode_content, _decode_display_metadata, _display_identity, _encode_content, _rows_to_conversation,
    )
    from session_rules.turns import split_user_originated_turn
    from tui_gateway.mobile_history_cache import history_pages
    limit = _mobile_limit(params)
    before = _mobile_limit(params, "before_row_id", 2**63 - 1, 2**63 - 1)

    def content_key(role, content, kind, metadata):
        if role == "user":
            handoff, live = split_user_originated_turn({"role": role, "content": _decode_content(content),
                "display_kind": kind, "display_metadata": _decode_display_metadata(metadata)})
            if handoff is not None and live is not None:
                return _encode_content(live.get("content"))
        return content

    def identity_key(role, content, timestamp, call_id, calls, tool_name, kind, metadata):
        return _display_identity((role, content_key(role, content, kind, metadata),
                                     timestamp, call_id, calls, tool_name))

    slots = ",".join("?" for _ in chain)
    # Stored identities avoid reading every content blob. Mobile historically keys
    # assistant tool calls by their payload (not stable call IDs); compute missing/tool-call
    # identities in Python batch after SQLite returns rows (zero SQLite UDF / per-row GIL).
    page_key = (tip_id, tuple(chain), before, limit)
    with db._read_ctx() as conn:
        token, rows = history_pages.lookup(db, conn, page_key)
        if rows is None:
            columns = {row[1] for row in conn.execute('PRAGMA table_info(messages)')}
            if 'display_identity' in columns:
                need_compute = "(display_identity IS NULL OR (role = 'assistant' AND tool_calls IS NOT NULL))"
                candidates = conn.execute(f"""
                    SELECT id, active,
                           CASE WHEN role = 'assistant' AND tool_calls IS NOT NULL THEN NULL ELSE display_identity END,
                           CASE WHEN {need_compute} THEN role ELSE NULL END,
                           CASE WHEN {need_compute} THEN content ELSE NULL END,
                           CASE WHEN {need_compute} THEN timestamp ELSE NULL END,
                           CASE WHEN {need_compute} THEN tool_call_id ELSE NULL END,
                           CASE WHEN {need_compute} THEN tool_calls ELSE NULL END,
                           CASE WHEN {need_compute} THEN tool_name ELSE NULL END,
                           CASE WHEN {need_compute} THEN display_kind ELSE NULL END,
                           CASE WHEN {need_compute} THEN display_metadata ELSE NULL END
                    FROM messages
                    WHERE session_id IN ({slots}) AND (active = 1 OR compacted = 1)
                    ORDER BY id ASC
                """, (*chain,)).fetchall()
            else:
                candidates = conn.execute(f"""
                    SELECT id, active, NULL, role, content, timestamp, tool_call_id,
                           tool_calls, tool_name, display_kind, display_metadata
                    FROM messages
                    WHERE session_id IN ({slots}) AND (active = 1 OR compacted = 1)
                    ORDER BY id ASC
                """, (*chain,)).fetchall()

            groups: dict[object, list[int | None]] = {}
            for row_id, active, stored_ident, role, content, timestamp, call_id, calls, tool_name, kind, metadata in candidates:
                ident = stored_ident if stored_ident is not None else identity_key(
                    role, content, timestamp, call_id, calls, tool_name, kind, metadata)
                grp = groups.get(ident)
                if grp is None:
                    groups[ident] = [row_id, row_id if active == 1 else None, row_id]
                else:
                    if row_id < grp[0]:
                        grp[0] = row_id
                    if active == 1 and (grp[1] is None or row_id > grp[1]):
                        grp[1] = row_id
                    if row_id > grp[2]:
                        grp[2] = row_id

            selected_pairs = sorted(
                ((grp[1] if grp[1] is not None else grp[2], grp[0])
                 for grp in groups.values() if grp[0] < before),
                key=lambda pair: pair[1], reverse=True)[:limit + 1]
            if not selected_pairs:
                rows = []
            else:
                values_sql = ",".join("(?,?)" for _ in selected_pairs)
                flat_params = [val for pair in selected_pairs for val in pair]
                rows = conn.execute(f"""
                    WITH page(id, logical_id) AS (VALUES {values_sql})
                    SELECT chosen.*, page.logical_id FROM page
                    JOIN messages chosen ON chosen.id = page.id
                    ORDER BY page.logical_id DESC
                """, flat_params).fetchall()
            history_pages.publish(token, page_key, rows)
    has_more = len(rows) > limit
    selected = list(reversed(rows[:limit]))
    profile_home = getattr(getattr(db, "db_path", None), "parent", None)
    messages = []
    for row in selected:
        history = _rows_to_conversation(db, [row], session_id=tip_id, include_ancestors=False,
                                           repair_alternation=False, include_row_ids=True)
        projected = _history_to_messages(history, profile_home=profile_home, image_dimensions=True)
        tool_calls = history[0].get("tool_calls") if history else None
        if not projected and row["role"] == "assistant" and tool_calls and row["display_kind"] != "hidden":
            from utils.image_probe import enrich_message_image_dimensions
            projected = [enrich_message_image_dimensions(
                {"role": "assistant", "text": "", "tool_calls": tool_calls}, home=profile_home,
            )]
        # Existing compact tool cards omit the result. Mobile history retains its full text too.
        for ordinal, message in enumerate(projected):
            message["row_id"] = row["id"]
            message["message_id"] = f"{row['id']}:{ordinal}"
            if tool_calls and "tool_calls" not in message:
                message["tool_calls"] = tool_calls
                from utils.image_probe import enrich_message_image_dimensions
                card_dims = enrich_message_image_dimensions(
                    {"tool_calls": tool_calls}, home=profile_home,
                ).get("image_dimensions")
                if card_dims:
                    message["image_dimensions"] = {**message.get("image_dimensions", {}), **card_dims}
            if message.get("role") == "tool":
                message["text"] = _coerce_message_text(_decode_content(row["content"]))
                message["timestamp"] = row["timestamp"]
                message["tool_call_id"] = row["tool_call_id"]
        messages.extend(projected)
    return {"messages": messages, "has_more": has_more,
            "before_row_id": selected[0]["logical_id"] if has_more and selected else None}


def _mobile_approvals(session, requests=()):
    from approval.gate import list_gateway_approvals
    from tui_gateway import server_requests
    local = {req["id"]: req for sid, record in list(_sessions.items()) if record is session
             for req in server_requests.open_requests(sid) if req["method"] == "approval"}
    out = []
    for pending in list_gateway_approvals(session["session_key"]):
        safe = _approval_request_payload(pending)
        associated = [req for req in local.values() if req["params"].get("request_id") == pending.get("request_id")]
        if associated:
            safe.pop("scoped_approval_response", None)
        if len(associated) == 1:
            safe.update({key: associated[0]["params"][key] for key in
                         ("scoped_approval_response", "request_epoch", "request_revision", "expires_at")
                         if key in associated[0]["params"]})
        safe["choices"] = [choice for choice in safe.get("choices", []) if choice in ("once", "deny")]
        out.append(safe)
    queue_ids = {pending.get("request_id") for pending in out}
    for request in requests:
        if request["method"] == "approval" and request["params"].get("request_id") not in queue_ids:
            safe = _approval_request_payload(request["params"])
            safe["request_id"] = request["id"]
            if request["id"] not in local:
                safe.pop("scoped_approval_response", None)
            safe["choices"] = [choice for choice in safe.get("choices", []) if choice in ("once", "deny")]
            out.append(safe)
    return out


def _mobile_open_requests(sid):
    """Bot replay offers only Bot authority; never mutate the canonical Desktop request."""
    from tui_gateway import server_requests
    local_ids = {request["id"] for request in server_requests.open_requests(sid)}
    out = []
    for request in _open_requests(sid):
        if request["method"] == "approval":
            params = _approval_request_payload(request["params"])
            params.update(allow_session=False, allow_permanent=False)
            if request["id"] not in local_ids:
                params.pop("scoped_approval_response", None)
            params["choices"] = [choice for choice in params["choices"] if choice in ("once", "deny")]
            request = {**request, "params": params}
        out.append(request)
    return out


def _mobile_snapshot(params):
    profile, home, sid, session, root, tip, chain = _mobile_scope(params)
    with _mobile_read_db(home) as db:
        history = _mobile_history_page(db, tip["id"], chain, params)
    with session["history_lock"]:
        inflight, queued = _inflight_snapshot(session), _queued_prompt_snapshot(session)
        running = bool(session.get("running"))
    requests = _mobile_open_requests(sid)
    pending_clarify = next(({**request["params"], "request_id": request["id"]}
                            for request in requests if request["method"] == "clarify"), None)
    if pending_clarify is not None and session.get("_compute_host_open_request", {}).get("id") == pending_clarify["request_id"]:
        pending_clarify.update(mobile_supported=False, owning_client="desktop")
    return _attach_todo_state({"profile": profile, "canonical_root_id": root["id"], "session_id": sid,
            "stored_session_id": tip["id"], "history": history, "running": running,
            "status": _session_live_status(sid, session), "inflight": inflight, "queued": queued,
            "pending_approvals": _mobile_approvals(session, requests),
            "pending_clarify": pending_clarify, "open_requests": requests,
            "notification_run": _mobile_notification_run(profile, root["id"])}, session)


@_mobile_handler("mobile.open")
def _(rid, params):
    profile, home = _mobile_profile(params)
    root_id = _mobile_string(params, "canonical_root_id")
    _mobile_limit(params)
    if current_transport() is None:
        raise ValueError("connection required")
    with _mobile_read_db(home) as db:
        _mobile_canonical_identity(db, root_id)
    # Strictness is enforced again INSIDE resume, before compatibility lookup/adoption.
    response = _methods["session.resume"](rid, {"profile": profile, "session_id": root_id,
        "strict_canonical_root_id": root_id, "defer_history": True, "omit_messages": True,
        "close_on_disconnect": False, "source": "desktop"})
    if "error" in response:
        return response
    snapshot = _mobile_snapshot({**params, "session_id": response["result"]["session_id"]})
    # Installed native clients answer via scoped mobile RPCs and snapshot replay;
    # they predate the generic client.capabilities handshake.
    from tui_gateway import server_requests
    server_requests.advertise(current_transport(), True)
    return _ok(rid, snapshot)


@_mobile_handler("mobile.snapshot")
def _(rid, params):
    return _ok(rid, _mobile_snapshot(params))


@_mobile_handler("mobile.submit")
def _(rid, params):
    from hermes_cli.input_sanitize import sanitize_user_prompt_text
    text = params.get("text")
    if not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > 256 * 1024:
        raise ValueError("text required or too large")
    if "\x1b" in text:
        return _err(rid, 4403, "terminal control sequences are unavailable in mobile Bot Chat")
    text = sanitize_user_prompt_text(text)
    if text.lstrip().startswith("/"):
        return _err(rid, 4403, "slash commands are unavailable in mobile Bot Chat")
    _profile, _home, sid, session, *_rest = _mobile_scope(params)
    with contextlib.suppress(Exception):
        from hermes_cli.web_routers.profile_sessions_cache import invalidate_profile_cache
        invalidate_profile_cache(_home)
    with contextlib.suppress(Exception):
        from tui_gateway.mobile_history_cache import history_pages
        history_pages.invalidate(_home)
    response = _methods["prompt.submit"](rid, {"session_id": sid, "text": text, "queued": True,
        "_mobile_expected_record": session, "_mobile_scope_params": params,
        **({key: params[key] for key in ("image_paths", "attachment_operation_ids")
            if params.get(key) is not None}),
        **({"origin": params["origin"]} if params.get("origin") is not None else {})})
    if "result" in response:
        response["result"]["accepted"] = response["result"].get("status") in ("streaming", "queued")
    return response


@_mobile_handler("mobile.stop")
def _(rid, params):
    _profile, _home, sid, session, *_rest = _mobile_scope(params)
    return _methods["session.interrupt"](rid, {"session_id": sid,
        "_mobile_expected_record": session, "_mobile_scope_params": params})


@_mobile_handler("mobile.approval.respond")
def _(rid, params):
    request_id = _mobile_string(params, "request_id")
    choice = _mobile_string(params, "choice")
    with _session_resume_lock:
        _profile, _home, sid, session, *_rest = _mobile_scope(params)
        with session["history_lock"]:
            _mobile_scope(params)
            return _mobile_approval_respond(rid, session, request_id, choice,
                                            params=params, expected_sid=sid)


@_mobile_handler("mobile.clarify.respond")
def _(rid, params):
    request_id = _mobile_string(params, "request_id")
    if not isinstance(params.get("answer"), str):
        raise ValueError("answer required")
    with _session_resume_lock:
        _profile, _home, sid, session, *_rest = _mobile_scope(params)
        # Compute-host prompts need a separately fenced worker response; do not search other runtimes.
        if session.get("_compute_host_open_request", {}).get("id") == request_id:
            return _err(rid, 4404, "this clarification must be answered on its owning client")
        with session["history_lock"]:
            _mobile_scope(params)
            return _respond(rid, {"request_id": request_id, "answer": params["answer"],
                                 "question_id": params.get("question_id", "")}, "answer",
                            allow_expired=True, expected_sid=sid, expected_event="clarify.request")


def register(server):
    prior = getattr(server, "_MOBILE_METHODS", ())
    bind_module(globals(), server, skip=("_",))
    if prior:
        server._MOBILE_METHODS += tuple(name for name in prior if name not in server._MOBILE_METHODS)
    server._LONG_HANDLERS = server._LONG_HANDLERS | {"mobile.bots", "mobile.open", "mobile.snapshot"}
