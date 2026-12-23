"""Authenticated registrations and canonical native event projection, never approval execution."""

import re

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()
method = _registry.method
_MOBILE_PUSH_METHODS = (
    "mobile.push.status", "mobile.push.register", "mobile.push.unregister",
    "mobile.activity.register", "mobile.activity.unregister",
    "mobile.push.refresh", "mobile.activity.refresh",
    "mobile.session_push.register", "mobile.session_push.refresh", "mobile.session_push.unregister",
    "mobile.session_activity.register", "mobile.session_activity.refresh", "mobile.session_activity.unregister",
    "mobile.widget.register", "mobile.widget.inbox.register", "mobile.widget.unregister", "mobile.session_push.presence",
    "mobile.inbox_push.register", "mobile.inbox_push.unregister",
    "mobile.session_push.policy", "mobile.session_activity.start_token.register",
    "mobile.session_activity.start_token.unregister",
)
_MOBILE_PUSH_STATUSES = {
    "tool.start": "usingTool", "tool.complete": "thinking", "message.delta": "responding",
    "thinking.delta": "thinking", "approval.request": "waitingForApproval",
    "clarify.request": "waitingForClarification",
}
_MOBILE_PUSH_EVENTS = frozenset(_MOBILE_PUSH_STATUSES) | {
    "message.start", "message.complete", "request.cancel", "todo.updated",
    "human_input.request", "request.updated", "connection.request", "connection.update"}
# Each accepted human prompt that will run as its own turn marks one message.start as human;
# continuations never pass prompt.submit. Markers older than this belong to turns that never ran.
_MOBILE_PUSH_HUMAN_MARKER_TTL = 3 * 3600
_EDIT_TOOLS = frozenset({"write_file", "patch", "apply_patch", "edit_file", "str_replace_editor"})
_TEST_COMMAND = re.compile(r"\b(pytest|run_tests|unittest|vitest|jest|xcodebuild\s+test|go\s+test|cargo\s+test|npm\s+(?:run\s+)?test)\b")
_STEP_LABELS = {
    "read_file": "Reading", "search_files": "Searching files", "execute_code": "Running code",
    "web_search": "Searching the web", "web_extract": "Reading the web", "delegate_task": "Delegating",
    "todo": "Updating the plan", "skill_view": "Reading a skill", "session_search": "Searching past chats",
    "vision_analyze": "Looking at an image", "image_generate": "Making an image",
}


def _mobile_push_service():
    from tui_gateway.mobile_push import _background_services_disabled, service_for_home
    if os.environ.get("HERMES_COMPUTE_HOST_CHILD") == "1" or _background_services_disabled():
        return None  # supervisor or gateway (:9120) owns mobile-push-outbox
    return service_for_home(_hermes_home)


def _raise_site(exc):
    """``module.function:line`` of the innermost Hermes frame on the raise path: names the refusing branch
    (a stdlib frame such as ``uuid`` would not), never request content."""
    from pathlib import Path, PurePath
    root = Path(__file__).parent.parent  # import-path form: the live box imports through the `current` symlink
    frames = []
    tb = exc.__traceback__
    while tb is not None:
        frames.append((tb.tb_frame.f_code, tb.tb_lineno))
        tb = tb.tb_next
    code, line = next(((c, n) for c, n in reversed(frames) if PurePath(c.co_filename).is_relative_to(root)), frames[-1])
    return f"{PurePath(code.co_filename).stem}.{code.co_name}:{line}"


def _mobile_push_handler(name):
    def decorate(fn):
        def handle(rid, params):
            import sqlite3
            from gateway.session_identity import authenticated_principal_digest as _principal_digest, is_authenticated_identity as _is_authenticated_identity
            identity = getattr(current_transport(), "auth_identity", None)
            if not _is_authenticated_identity(identity):
                return _err(rid, 4403, "authenticated mobile identity required")
            try:
                from tui_gateway.mobile_push_adoption import adopt_mobile_identity
                principal = _principal_digest(identity)
                if params.get("installation_id"):
                    adopt_mobile_identity(_hermes_home, _mobile_push_service(), identity, principal, params["installation_id"])
                return fn(rid, params, principal)
            except (ValueError, FileNotFoundError, TypeError) as exc:
                reason = next(cls.__name__ for cls in (ValueError, FileNotFoundError, TypeError) if isinstance(exc, cls))
                logger.warning("mobile_notification_refused method=%s reason=%s site=%s", name, reason, _raise_site(exc))
                return _err(rid, 4400, "invalid mobile notification scope or registration")
            except (sqlite3.Error, RuntimeError, OSError):
                return _err(rid, 4401, "mobile notifications temporarily unavailable")
        return method(name)(handle)
    return decorate


@_mobile_push_handler("mobile.push.status")
def _(rid, params, principal):
    return _ok(rid, {"available": _mobile_push_service() is not None, "protocol_version": 1})


def _mobile_push_register(rid, params, principal, kind):
    from tui_gateway.mobile_push import Scope
    service = _mobile_push_service()
    if service is None:
        return _err(rid, 4405, "mobile notifications are not configured")
    profile, _home, _sid, session, root, *_rest = _mobile_scope(params)
    push_scope = Scope("native", profile, root["id"])
    options = {"installation_id": params.get("installation_id"), "connection_id": params.get("connection_id"),
        "token": params.get("activity_token" if kind == "activity" else "device_token"),
        "environment": params.get("environment"), "kind": kind}
    if kind == "activity":
        options.update(activity_id=params.get("activity_id"), run_id=params.get("run_id"))
    else:
        options["categories"] = params.get("categories", ("attention", "completion"))
        options["preview_enabled"] = params.get("preview_enabled", False)
    receipt = service.register(principal, push_scope, **options)
    session["_mobile_push_scope"] = push_scope
    return _ok(rid, receipt)


@_mobile_push_handler("mobile.push.register")
def _(rid, params, principal):
    return _mobile_push_register(rid, params, principal, "alert")


@_mobile_push_handler("mobile.activity.register")
def _(rid, params, principal):
    return _mobile_push_register(rid, params, principal, "activity")


def _mobile_push_refresh(rid, params, principal, kind):
    service = _mobile_push_service()
    if service is None:
        return _err(rid, 4405, "mobile notifications are not configured")

    def accepts_scope(scope):
        if scope.surface != "native":
            return False
        try:
            _profile, home = _mobile_profile({"profile": scope.profile})
            with _mobile_read_db(home) as db:
                _mobile_canonical_identity(db, scope.session_id)
            return True
        except (ValueError, FileNotFoundError):
            return False

    options = {"installation_id": params.get("installation_id"), "connection_id": params.get("connection_id"),
        "token": params.get("activity_token" if kind == "activity" else "device_token"),
        "environment": params.get("environment"), "kind": kind, "accepts_scope": accepts_scope}
    if kind == "activity":
        options.update(activity_id=params.get("activity_id"), run_id=params.get("run_id"))
    else:
        options["categories"] = params.get("categories", ("attention", "completion"))
        options["preview_enabled"] = params.get("preview_enabled", False)
    return _ok(rid, service.refresh(principal, **options))


@_mobile_push_handler("mobile.push.refresh")
def _(rid, params, principal):
    return _mobile_push_refresh(rid, params, principal, "alert")


@_mobile_push_handler("mobile.activity.refresh")
def _(rid, params, principal):
    return _mobile_push_refresh(rid, params, principal, "activity")


def _mobile_push_unregister(rid, params, principal, kind=None):
    from tui_gateway.mobile_push import unregister_for_home
    service = _mobile_push_service()
    options = dict(installation_id=params.get("installation_id"), connection_id=params.get("connection_id"),
                   subscription_id=params.get("subscription_id"), kind=kind)
    removed = (service.unregister(principal, **options) if service else
               unregister_for_home(_hermes_home, principal, **options))
    return _ok(rid, {"removed": removed})


@_mobile_push_handler("mobile.push.unregister")
def _(rid, params, principal):
    return _mobile_push_unregister(rid, params, principal)


@_mobile_push_handler("mobile.activity.unregister")
def _(rid, params, principal):
    if not params.get("subscription_id"):
        raise ValueError("subscription_id required")
    return _mobile_push_unregister(rid, params, principal, "activity")


def _mobile_session_destination(params, *, allow_canonical=False):
    from tui_gateway.mobile_session_scope import resolve_destination
    profile, home = _mobile_profile(params)
    return resolve_destination(profile, home, _mobile_string(params, "stored_session_id"), allow_canonical=allow_canonical)


def _mobile_session_register(rid, params, principal, kind):
    service = _mobile_push_service()
    if service is None:
        return _err(rid, 4405, "mobile notifications are not configured")
    # Enable Live Activities for Ava's own Home chat (native surface) alongside ordinary chats.
    destination, tip, _title = _mobile_session_destination(params, allow_canonical=(kind == "activity"))
    token_key = {"alert": "device_token", "activity": "activity_token", "widget": "widget_token"}[kind]
    options = dict(installation_id=params.get("installation_id"), connection_id=params.get("connection_id"),
                   token=params.get(token_key, "" if kind == "widget" else None), environment=params.get("environment"), kind=kind)
    if kind == "activity":
        options.update(activity_id=params.get("activity_id"), run_id=params.get("run_id"))
    elif kind == "widget":
        options.update(read_token=params.get("read_token"))
    else:
        options.update(categories=params.get("categories", ("attention", "completion")),
                       preview_enabled=params.get("preview_enabled", False))
    receipt = service.register(principal, destination, **options)
    receipt.update(destination={"surface": destination.surface, "profile": destination.profile,
                                "session_id": destination.session_id}, resolved_session_id=tip,
                   notification_run=_mobile_push_run_snapshot(service, destination))
    if kind == "widget":
        from tui_gateway.mobile_widget_http import SNAPSHOT_PATH
        receipt["snapshot_path"] = SNAPSHOT_PATH
    return _ok(rid, receipt)


@_mobile_push_handler("mobile.session_push.register")
def _(rid, params, principal):
    return _mobile_session_register(rid, params, principal, "alert")


@_mobile_push_handler("mobile.session_activity.register")
def _(rid, params, principal):
    return _mobile_session_register(rid, params, principal, "activity")


@_mobile_push_handler("mobile.widget.register")
def _(rid, params, principal):
    return _mobile_session_register(rid, params, principal, "widget")


@_mobile_push_handler("mobile.widget.inbox.register")
def _(rid, params, principal):
    from tui_gateway.mobile_widget_inbox import profile_home
    service = _mobile_push_service()
    if service is None:
        return _err(rid, 4405, "mobile notifications are not configured")
    profile = _mobile_string(params, "profile")
    home = profile_home(profile)
    return _ok(rid, service.store.register_widget_inbox(principal,
        installation_id=params.get("installation_id"), connection_id=params.get("connection_id"),
        profile=profile, home=home, token=params.get("read_token")))


@_mobile_push_handler("mobile.inbox_push.register")
def _(rid, params, principal):
    from tui_gateway import mobile_inbox_invalidation
    from tui_gateway.mobile_widget_inbox import profile_home
    service = _mobile_push_service()
    if service is None:
        return _err(rid, 4405, "mobile notifications are not configured")
    if params.get("environment") not in service.environments:
        raise ValueError("delivery environment unavailable")
    profile = _mobile_string(params, "profile")
    profile_home(profile)  # an existing profile store, exactly as the widget Inbox grant requires
    return _ok(rid, mobile_inbox_invalidation.register(service.store, principal,
        installation_id=params.get("installation_id"), connection_id=params.get("connection_id"),
        profile=profile, device_token=params.get("device_token"), environment=params.get("environment")))


@_mobile_push_handler("mobile.inbox_push.unregister")
def _(rid, params, principal):
    return _mobile_push_unregister(rid, params, principal, "background")


@_mobile_push_handler("mobile.session_push.presence")
def _(rid, params, principal):
    service = _mobile_push_service()
    if service is None:
        return _err(rid, 4405, "mobile notifications are not configured")
    destination, _tip, _title = _mobile_session_destination(params)
    return _ok(rid, service.store.presence(principal, destination,
        installation_id=params.get("installation_id"), connection_id=params.get("connection_id"),
        foreground=params.get("foreground")))


@_mobile_push_handler("mobile.session_push.policy")
def _(rid, params, principal):
    """Read (no ``policy``) or set this device's alert policy: "all" listed chats or "opened"."""
    service = _mobile_push_service()
    if service is None:
        return _err(rid, 4405, "mobile notifications are not configured")
    ids = dict(installation_id=params.get("installation_id"), connection_id=params.get("connection_id"))
    if params.get("policy") is None:
        return _ok(rid, service.store.policy(principal, **ids))
    return _ok(rid, service.set_policy(principal, **ids, policy=params.get("policy"),
        token=params.get("device_token"), environment=params.get("environment"),
        categories=params.get("categories", ("attention", "completion")),
        preview_enabled=params.get("preview_enabled", False)))


@_mobile_push_handler("mobile.session_activity.start_token.register")
def _(rid, params, principal):
    service = _mobile_push_service()
    if service is None:
        return _err(rid, 4405, "mobile notifications are not configured")
    return _ok(rid, service.register_start_token(principal, installation_id=params.get("installation_id"),
        connection_id=params.get("connection_id"), token=params.get("start_token"),
        environment=params.get("environment")))


@_mobile_push_handler("mobile.session_activity.start_token.unregister")
def _(rid, params, principal):
    from tui_gateway.mobile_push import unregister_start_token_for_home
    # Revocation holds even when delivery is disabled or its credential is missing.
    return _ok(rid, {"removed": unregister_start_token_for_home(_hermes_home, principal,
        installation_id=params.get("installation_id"), connection_id=params.get("connection_id"))})


def _mobile_session_refresh(rid, params, principal, kind):
    service = _mobile_push_service()
    if service is None:
        return _err(rid, 4405, "mobile notifications are not configured")
    def accepts_scope(scope):
        if kind == "activity" and scope.surface == "native":
            try:
                _profile, home = _mobile_profile({"profile": scope.profile})
                with _mobile_read_db(home) as db:
                    _mobile_canonical_identity(db, scope.session_id)
                return True
            except (ValueError, FileNotFoundError):
                return False
        if scope.surface != "native_session":
            return False
        try:
            destination, _tip, _title = _mobile_session_destination(
                {"profile": scope.profile, "stored_session_id": scope.session_id})
            return destination == scope
        except (ValueError, FileNotFoundError):
            return False
    options = dict(installation_id=params.get("installation_id"), connection_id=params.get("connection_id"),
                   token=params.get("activity_token" if kind == "activity" else "device_token"),
                   environment=params.get("environment"), kind=kind, accepts_scope=accepts_scope)
    if kind == "activity":
        options.update(activity_id=params.get("activity_id"), run_id=params.get("run_id"))
    else:
        options.update(categories=params.get("categories", ("attention", "completion")),
                       preview_enabled=params.get("preview_enabled", False))
    return _ok(rid, service.refresh(principal, **options))


@_mobile_push_handler("mobile.session_push.refresh")
def _(rid, params, principal):
    return _mobile_session_refresh(rid, params, principal, "alert")


@_mobile_push_handler("mobile.session_activity.refresh")
def _(rid, params, principal):
    return _mobile_session_refresh(rid, params, principal, "activity")


def _mobile_session_unregister(rid, params, principal, kind):
    from tui_gateway.mobile_push import unregister_for_home
    # Activities unregister by explicit subscription_id across both ordinary and Ava Home (native) surfaces.
    surface = None if kind == "activity" else "native_session"
    options = dict(installation_id=params.get("installation_id"), connection_id=params.get("connection_id"),
                   subscription_id=params.get("subscription_id"), kind=kind, surface=surface)
    service = _mobile_push_service()
    removed = service.unregister(principal, **options) if service else unregister_for_home(_hermes_home, principal, **options)
    return _ok(rid, {"removed": removed})


@_mobile_push_handler("mobile.session_push.unregister")
def _(rid, params, principal):
    return _mobile_session_unregister(rid, params, principal, "alert")


@_mobile_push_handler("mobile.session_activity.unregister")
def _(rid, params, principal):
    if not params.get("subscription_id"):
        raise ValueError("subscription_id required")
    return _mobile_session_unregister(rid, params, principal, "activity")


@_mobile_push_handler("mobile.widget.unregister")
def _(rid, params, principal):
    return _mobile_session_unregister(rid, params, principal, "widget")


def _mobile_push_scope_for_session(session, refresh=False):
    from hermes_cli.profiles import list_profiles
    from tui_gateway.mobile_push import Scope
    if not refresh and session.get("_mobile_push_scope") is not None:
        return session["_mobile_push_scope"]
    session.pop("_mobile_push_scope", None)
    home = Path(session.get("profile_home") or _hermes_home).resolve()
    try:
        with _mobile_read_db(home) as db:
            root, tip, _chain = _mobile_canonical_identity(db)
    except ValueError:
        return _mobile_ordinary_push_scope(session, home)
    if session.get("session_key") != tip["id"]:
        return _mobile_ordinary_push_scope(session, home)
    profile = next((p for p in list_profiles() if Path(p.path).resolve() == home), None)
    if profile is not None:
        session["_mobile_push_scope"] = Scope("native", profile.name, root["id"])
        session["_mobile_push_listed"] = True  # a canonical Bot Chat is a Team row
        ui_meta = _read_profile_yaml(home).get("ui_meta", {})
        bot_meta = ui_meta.get("hermes-bots", {}) if isinstance(ui_meta, dict) else {}
        title = bot_meta.get("title") if isinstance(bot_meta, dict) else None
        session["_mobile_push_title"] = title or profile.display_name or profile.name
    return session.get("_mobile_push_scope")


def _mobile_ordinary_push_scope(session, home):
    from hermes_cli.profiles import list_profiles
    from tui_gateway.mobile_session_scope import listed_chat, resolve_destination
    profile = next((p for p in list_profiles() if Path(p.path).resolve() == home), None)
    if profile is None:
        return None
    destination, tip, title = resolve_destination(profile.name, home, session.get("session_key"))
    if session.get("session_key") != tip:
        return None
    session["_mobile_push_scope"] = destination
    session["_mobile_push_title"] = title
    session["_mobile_push_listed"] = listed_chat(home, destination.session_id)
    return destination


def _mobile_notification_run(profile, root_id):
    from tui_gateway.mobile_push import Scope
    try:
        service = _mobile_push_service()
        return _mobile_push_run_snapshot(service, Scope("native", profile, root_id)) if service else None
    except Exception as error:
        logger.warning("mobile push snapshot unavailable (%s)", type(error).__name__)
        return None


def _mobile_push_run_snapshot(service, scope):
    from tui_gateway.mobile_push_payloads import AlertPreview, ATTENTION
    run = service.store.current_run(scope)
    if not run:
        return None
    result = {key: run[key] for key in ("run_id", "status", "started_at", "updated_at")}
    preview = AlertPreview.from_json(run.get("presentation"))
    if run["status"] in ATTENTION and preview and preview.attention:
        result.update(pending_count=preview.attention["count"], pending_input=preview.attention["primary"],
                      nearest_expires_at=preview.attention["nearest_expires_at"])
    return result


def _mobile_push_step(payload):
    """A few words for what a tool is doing; private (paths), so shown only with previews on."""
    name = str(payload.get("name") or "").lower().split("__")[-1]
    args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
    path = args.get("path") or args.get("file_path")
    base = Path(path).name[:40] if isinstance(path, str) and path.strip() else ""
    if name in _EDIT_TOOLS:
        return f"Editing {base}" if base else "Editing files"
    if name == "read_file" and base:
        return f"Reading {base}"
    if name in {"terminal", "shell", "bash"}:
        command = str(args.get("command") or payload.get("context") or "")
        return "Running tests" if _TEST_COMMAND.search(command) else "Running a command"
    if name.startswith("browser"):
        return "Browsing"
    if name in _STEP_LABELS:
        return _STEP_LABELS[name]
    return ("Using " + name.replace("_", " "))[:40] if name else ""


def _mobile_push_agent_count(session):
    """Delegated agents this chat is waiting on, from the in-process registry (counts only)."""
    try:
        from agent.subagents.registry import _active_subagents, _active_subagents_lock
        home = str(Path(session.get("profile_home") or _hermes_home).resolve())
        owners = {session.get("session_key"), getattr(session.get("agent"), "session_id", None)} - {None, ""}
        with _active_subagents_lock:
            return sum(1 for row in _active_subagents.values()
                       if row.get("owner_profile_home") == home and row.get("owner_conversation_id") in owners
                       and row.get("status") in {"running", "queued"})
    except Exception:
        return 0


def _mobile_push_crew(session):
    """Up to 4 delegated crew entries ``[{id, name?, label, done}]``; never invent names."""
    try:
        from agent.subagents.registry import _active_subagents, _active_subagents_lock
        home = str(Path(session.get("profile_home") or _hermes_home).resolve())
        owners = {session.get("session_key"), getattr(session.get("agent"), "session_id", None)} - {None, ""}
        with _active_subagents_lock:
            rows = [
                row for row in _active_subagents.values()
                if row.get("owner_profile_home") == home and row.get("owner_conversation_id") in owners
                and row.get("status") in {"running", "queued", "completed", "done"}
            ]
        crew = []
        for idx, row in enumerate(rows[:4]):
            ident = str(row.get("id") or row.get("task_id") or f"helper-{idx + 1}")
            label = str(row.get("goal") or row.get("label") or row.get("task") or "Working")
            item = {"id": ident, "label": label, "done": row.get("status") in {"completed", "done"}}
            raw_name = row.get("agent_name") or row.get("name")
            if isinstance(raw_name, str) and raw_name.strip():
                item["name"] = raw_name.strip()
            crew.append(item)
        return crew or None
    except Exception:
        return None


def _mobile_push_choices(session, sid, attention):
    """Up to 2 short single-select clarify choices (<= 18 chars); never for secure prompts."""
    if not attention:
        return None
    target = attention["primary"]
    if target.get("category") == "HERMEX_SECURE_INPUT_V1" or target.get("method") != "clarify":
        return None
    from tui_gateway.mobile_push_attention import request_frames, updated_frame
    frame = request_frames(session, sid).get(target.get("request_id"))
    if frame is None:
        return None
    frame = updated_frame(session, frame)
    q = next((q for q in frame["params"].get("questions", [])
              if q.get("qid") == target.get("question_id")), None)
    if not isinstance(q, dict) or q.get("multi_select"):
        return None
    raw = q.get("choices")
    if not isinstance(raw, list):
        return None
    short = [c.strip() for c in raw if isinstance(c, str) and 0 < len(c.strip()) <= 18]
    return short[:2] if short else None


def _mobile_push_plan(session):
    todos = (session.get("todo_state") or {}).get("todos") if isinstance(session.get("todo_state"), dict) else None
    if not isinstance(todos, list):
        return 0, 0
    states = [t.get("status") for t in todos if isinstance(t, dict) and t.get("status") != "cancelled"]
    return sum(1 for state in states if state == "completed"), len(states)


def _mobile_push_presentation(session, push_scope, *, reply="", ask="", attention=None, reply_row_id=None,
                              choices=None, resolved_on=""):
    from tui_gateway.mobile_push_payloads import AlertPreview, agent_id
    done, total = session.get("_mobile_push_plan") or (0, 0)
    if attention and attention["primary"]["category"] == "HERMEX_SECURE_INPUT_V1":
        return AlertPreview(attention=attention, portrait_key=agent_id(push_scope.profile) or "")
    step_label = session.get("_mobile_push_step") or ""
    alert_cat = (
        "approval"
        if attention and attention["primary"].get("method") == "approval"
        else ""
    )
    return AlertPreview(title=session.get("_mobile_push_title") or push_scope.profile, reply=reply, ask=ask,
                        step=step_label, agents=session.get("_mobile_push_agents") or 0,
                        plan_done=done, plan_total=total, attention=attention,
                        tool=session.get("_mobile_push_tool") or "",
                        step_id=session.get("_mobile_push_step_id") or "",
                        step_started_at=session.get("_mobile_push_step_started_at") or 0,
                        stage_label=step_label,
                        alert_category=alert_cat,
                        alert_summary=ask if alert_cat else "",
                        reply_row_id=reply_row_id,
                        stored_session_id=str(session.get("session_key") or ""),
                        portrait_key=agent_id(push_scope.profile) or "",
                        last_step=session.get("_mobile_push_last_step") or "",
                        crew=session.get("_mobile_push_crew"),
                        choices=choices,
                        resolved_on=resolved_on)


def _mobile_push_capture(obj):
    """Share event publication ordering with request cuts; never await Apple."""
    from tui_gateway.session_stream_cut import publication_lock
    params = obj.get("params")
    session = _sessions.get(params.get("session_id")) if isinstance(params, dict) else None
    if session is not None:
        with publication_lock(session):
            return _mobile_push_capture_ordered(obj)
    return _mobile_push_capture_ordered(obj)


def _mobile_push_event_status(session, event, payload, current, attention):
    from tui_gateway.human_input import HUMAN_METHODS
    from tui_gateway.mobile_push_attention import status_for
    if attention is not None and event != "message.complete":
        return status_for(attention)
    if event == "todo.updated":
        if current is None or current in {"complete", "failed", "cancelled"}:
            return None
        session["_mobile_push_plan"] = _mobile_push_plan({"todo_state": payload})
        return current
    if event == "request.cancel":
        return "thinking" if payload.get("method") in HUMAN_METHODS else None
    if event in {"connection.request", "connection.update", "human_input.request", "request.updated"}:
        return "thinking"
    if event == "message.complete":
        return {"error": "failed", "interrupted": "cancelled"}.get(payload.get("status"), "complete")
    return _MOBILE_PUSH_STATUSES[event]


def _mobile_push_frame(obj):
    from tui_gateway.human_input import HUMAN_METHODS
    params = obj.get("params")
    if not isinstance(params, dict):
        return None
    method = obj.get("method")
    if method == "event":
        event = params.get("type")
        payload = params.get("payload") or {}
    elif method in HUMAN_METHODS and isinstance(obj.get("id"), str):
        event = (f"{method}.request" if method in {"approval", "clarify"} and not params.get("request_epoch")
                 else "human_input.request")
        payload = {**params, "request_id": obj["id"]}
    else:
        return None
    if not isinstance(payload, dict) or event not in _MOBILE_PUSH_EVENTS:
        return None
    return params, method, event, payload


def _mobile_push_capture_ordered(obj):
    from tui_gateway import server_requests
    from tui_gateway.human_input import HUMAN_METHODS
    from tui_gateway.mobile_push_attention import (
        attention_state, input_preview, input_preview_for_target, note_connection,
        note_update, pending_projection, status_for, target_id,
    )
    parsed = _mobile_push_frame(obj)
    if parsed is None:
        return
    params, method, event, payload = parsed
    try:
        if event in {"connection.request", "connection.update", "request.updated"} or method in HUMAN_METHODS:
            from tui_gateway.mobile_inbox_invalidation import note_runtime_session
            note_runtime_session(params.get("session_id", ""))
        if not params.get("session_id"):
            from tui_gateway.mobile_push_attention import project_connection_attention
            service = _mobile_push_service()
            if service is not None:
                project_connection_attention(service)
            return
        session = _sessions.get(params.get("session_id"))
        if not session or obj.get("id") in session.get("_mobile_push_retired_requests", set()):
            return
        note_connection(session, event, payload, time.time())
        note_update(session, event, payload)
        current = session.get("_mobile_push_status")
        # Token streams: nothing changes after the first delta of a phase, so skip all work.
        if (event, current) in {("message.delta", "responding"), ("thinking.delta", "thinking")}:
            return
        service = _mobile_push_service()
        if service is None:
            return
        push_scope = _mobile_push_scope_for_session(session, refresh=event == "message.start")
        if push_scope is None:
            return
        if event == "message.start":
            now = time.monotonic()
            pending = [t for t in session.get("_mobile_push_human_turns") or () if now - t < _MOBILE_PUSH_HUMAN_MARKER_TTL]
            human = bool(pending)
            session["_mobile_push_human_turns"] = pending[1:]
            origin_turns = [entry for entry in session.get("_mobile_push_origin_turns") or ()
                            if now - entry[0] < _MOBILE_PUSH_HUMAN_MARKER_TTL]
            origin_kind = origin_turns[0][1] if origin_turns else ""
            session["_mobile_push_origin_turns"] = origin_turns[1:]
            # Continuations announce message.start before _run_prompt_submit announces it again.
            prior = session.get("_mobile_push_run_id") if current == "starting" else None
            session.update(_mobile_push_step="", _mobile_push_last_step="", _mobile_push_tool="",
                           _mobile_push_step_id="", _mobile_push_step_started_at=0,
                           _mobile_push_agents=_mobile_push_agent_count(session),
                           _mobile_push_crew=_mobile_push_crew(session),
                           _mobile_push_plan=_mobile_push_plan(session),
                           _mobile_push_projected_targets={},
                           _mobile_push_transition_seq=0)
            preview = _mobile_push_presentation(session, push_scope)
            # Desktop/Mac-started runs push-to-start after 15s so short replies never flash a card;
            # phone-originated human turns start locally on the phone.
            remote_start_delay = 15 if (human and origin_kind == "desktop") else 0
            run = service.start_run(push_scope, reuse_run_id=prior, listed=bool(session.get("_mobile_push_listed")),
                                    continuation=not human, preview=preview, origin_kind=origin_kind,
                                    remote_start_delay=remote_start_delay)
            if run["run_id"] != prior:
                session.update(_mobile_push_run_id=run["run_id"], _mobile_push_status="starting",
                               _mobile_push_sig=preview.to_json())
            return
        run_id = session.get("_mobile_push_run_id")
        if not run_id:
            return  # do not bind an old run to an unrelated runtime after restart
        sid = params.get("session_id")
        targets = pending_projection(session, sid, time.time())
        attention = attention_state(targets)
        status = _mobile_push_event_status(session, event, payload, current, attention)
        if status is None:
            return
        if event == "tool.start":
            prev_step = session.get("_mobile_push_step") or ""
            next_step = _mobile_push_step(payload)
            if prev_step and prev_step != next_step:
                session["_mobile_push_last_step"] = prev_step
            session["_mobile_push_step"] = next_step
            session.update(_mobile_push_tool=payload.get("name") or "",
                           _mobile_push_step_id=payload.get("tool_id") or "",
                           _mobile_push_step_started_at=time.time())
        elif event != "todo.updated" and status != "usingTool":
            prev_step = session.get("_mobile_push_step") or ""
            if event == "tool.complete" and prev_step:
                session["_mobile_push_last_step"] = prev_step
            session.update(_mobile_push_step="", _mobile_push_tool="",
                           _mobile_push_step_id="", _mobile_push_step_started_at=0)
        if event in {"tool.start", "tool.complete"}:
            session["_mobile_push_agents"] = _mobile_push_agent_count(session)
            session["_mobile_push_crew"] = _mobile_push_crew(session)
        persisted_turn = payload.get("persisted_turn") if isinstance(payload.get("persisted_turn"), dict) else None
        raw_reply_row_id = (
            persisted_turn.get("final_assistant_row_id")
            if status == "complete" and persisted_turn
            else None
        )
        reply_row_id = raw_reply_row_id if type(raw_reply_row_id) is int and raw_reply_row_id > 0 else None
        resolved_on_card = ""
        if event == "request.cancel" and payload.get("reason") == "resolved":
            src = server_requests.resolved_source(str(payload.get("id") or ""))
            resolved_on_card = "your Mac" if src == "desktop" else ("your phone" if src == "mobile" else "")
        preview = _mobile_push_presentation(
            session, push_scope, reply=payload.get("text", "") if status == "complete" else "",
            ask=input_preview(session, sid, attention),
            attention=attention, reply_row_id=reply_row_id,
            choices=_mobile_push_choices(session, sid, attention),
            resolved_on=resolved_on_card)
        signature = preview.to_json()

        # Multi-request projection & per-request resolution tracking (work on a copy until record() succeeds).
        import hashlib
        projected = dict(session.get("_mobile_push_projected_targets") or {})
        active_ids = {tid for t in targets if (tid := target_id(t))}
        cancel_id = payload.get("id") if event == "request.cancel" else (
            payload.get("op_id") if event == "connection.update" and (payload.get("settled") or payload.get("settled_at")) else None
        )
        resolved_requests = []
        preview_title = session.get("_mobile_push_title") or push_scope.profile
        for old_tid in list(projected):
            if old_tid not in active_ids:
                meta = projected.pop(old_tid)
                reason = payload.get("reason") if event == "request.cancel" and old_tid == cancel_id else "resolved"
                source = server_requests.resolved_source(old_tid)
                resolved_on = "your Mac" if source == "desktop" else ("your phone" if source == "mobile" else "")
                resolved_requests.append({
                    "request_id": old_tid,
                    "method": meta.get("method", ""),
                    "reason": str(reason or "resolved"),
                    "resolved_on": resolved_on,
                    "preview_title": preview_title,
                })
        if isinstance(cancel_id, str) and cancel_id and cancel_id not in active_ids and all(
            r["request_id"] != cancel_id for r in resolved_requests
        ):
            source = server_requests.resolved_source(cancel_id)
            resolved_on = "your Mac" if source == "desktop" else ("your phone" if source == "mobile" else "")
            resolved_requests.append({
                "request_id": cancel_id,
                "method": str(payload.get("method") or ""),
                "reason": str(payload.get("reason") or "resolved"),
                "resolved_on": resolved_on,
                "preview_title": preview_title,
            })

        attention_alerts = None
        if status in {"waitingForApproval", "waitingForClarification"} and attention:
            attention_alerts = []
            for tgt in targets:
                tid = target_id(tgt)
                tgt_expires = tgt.get("expires_at")
                tgt_att = {
                    "count": attention["count"],
                    "primary": tgt,
                    "nearest_expires_at": (
                        tgt_expires if tgt_expires is not None else attention["nearest_expires_at"]
                    ),
                }
                tgt_ask = input_preview_for_target(session, sid, tgt)
                tgt_preview = _mobile_push_presentation(
                    session, push_scope, ask=tgt_ask, attention=tgt_att,
                )
                # Key idempotency on this target's own fields (revision, qid, ask, actions), not sibling count.
                tgt_sig = hashlib.sha256(
                    json.dumps({"target": tgt, "ask": tgt_ask}, sort_keys=True).encode()
                ).hexdigest()[:24]
                if not tid:
                    attention_alerts.append((f"ask:{tgt_sig}", tgt_preview, status_for(tgt_att)))
                    continue
                prior_meta = projected.get(tid)
                if prior_meta is None or prior_meta.get("sig") != tgt_sig:
                    rev = tgt.get("request_revision")
                    rev_tag = f"r{rev}" if isinstance(rev, int) else tgt_sig[:8]
                    item_eid = f"ask:{tid}:{rev_tag}:{tgt_sig[:12]}"
                    attention_alerts.append((item_eid, tgt_preview, status_for(tgt_att)))
                    projected[tid] = {"sig": tgt_sig, "method": str(tgt.get("method") or "")}

        if status == current and signature == session.get("_mobile_push_sig") and not attention_alerts and not resolved_requests:
            return
        request_id = payload.get("id") if event == "request.cancel" else payload.get("request_id")
        cut = hashlib.sha256(signature.encode()).hexdigest()[:24]
        # Give genuine follow-up/repeat state transitions a unique event_id while keeping exact replays idempotent.
        if event in {"message.complete", "human_input.request", "approval.request", "clarify.request"} and request_id:
            event_id = f"{event}:{request_id}:{cut}"
        elif event == "message.complete":
            event_id = f"{event}:{params.get('seq', 0)}:{cut}"
        else:
            seq = int(session.get("_mobile_push_transition_seq") or 0) + 1
            session["_mobile_push_transition_seq"] = seq
            event_id = f"{event}:{request_id or params.get('seq', 0)}:{seq}:{cut}"
        defer = session.get("_mobile_push_defer_complete")
        if event == "message.complete" and status == "complete" and isinstance(defer, list):
            # Capture immutable run identity & preview now under publication_lock; prompt_turn.py
            # flushes it exactly once in finally right after settle_after_run, lease release,
            # and running=False.
            defer.append((push_scope, run_id, event_id, status, preview, signature))
            return
        service.record(
            push_scope, run_id, event_id, status, preview=preview,
            attention_alerts=attention_alerts, resolved_requests=resolved_requests,
        )
        session.update(
            _mobile_push_status=status,
            _mobile_push_sig=signature,
            _mobile_push_projected_targets=projected,
        )
    except Exception as error:  # health: allow BLE001 -- projection is best-effort; traceback text can expose private inputs
        # Delivery is a projection. A disk/provider problem must not terminate the turn,
        # and exception messages may contain a path or token, so log only their class.
        logger.warning("mobile push event projection unavailable (%s)", type(error).__name__)


def _flush_deferred_mobile_push_complete(session, deferred):
    """Deliver any completion APNs captured during ``message.complete`` exactly once, after settle & lease release."""
    if not deferred:
        return
    from tui_gateway.session_stream_cut import publication_lock
    pending = list(deferred)
    deferred.clear()
    for push_scope, run_id, event_id, status, preview, signature in pending:
        try:
            with publication_lock(session):
                service = _mobile_push_service()
                if service is not None:
                    service.record(push_scope, run_id, event_id, status, preview=preview)
                else:
                    from tui_gateway.mobile_push import _offline_store
                    _offline_store(
                        _hermes_home,
                        lambda store, sc=push_scope, rid=run_id, eid=event_id, st=status, pv=preview:
                        store.record(sc, rid, eid, st, preview=pv),
                    )
                if session.get("_mobile_push_run_id") == run_id:
                    session.update(_mobile_push_status=status, _mobile_push_sig=signature)
        except Exception as error:
            logger.warning("mobile push deferred completion unavailable (%s)", type(error).__name__)


def _mobile_push_finish(session, status):
    try:
        service = _mobile_push_service()
        scope = session.get("_mobile_push_scope")
        run_id = session.get("_mobile_push_run_id")
        if scope and run_id:
            terminal = {"error": "failed", "interrupted": "cancelled"}.get(status, "complete")
            if service is not None:
                service.record(scope, run_id, "turn-finally", terminal)
            else:
                from tui_gateway.mobile_push import _offline_store
                _offline_store(_hermes_home, lambda store: store.record(scope, run_id, "turn-finally", terminal))
            session["_mobile_push_status"] = terminal
    except Exception as error:
        logger.warning("mobile push terminal projection unavailable (%s)", type(error).__name__)


def _mobile_push_note_submission(session, params, status="streaming"):
    """KTD7: an accepted human prompt names the chat's latest human origin.

    A phone stamps ``origin`` {installation_id, connection_id} on an authenticated transport and
    becomes eligible for push-to-start; any other human submission (Desktop) clears eligibility.
    Relayed or hosted turns are not human input and leave it alone. A prompt that will run as its
    own turn (streaming, queued) marks that turn's message.start as human however long it waits in
    the queue; steered or redirected input joins the running turn and marks nothing.
    """
    if params.get("_turn_author") is not None or params.get("_hosted_task") is not None:
        return
    try:
        service = _mobile_push_service()
        if service is None:
            return
        if status in {"streaming", "queued"}:
            session["_mobile_push_human_turns"] = [*(session.get("_mobile_push_human_turns") or ()), time.monotonic()]
        push_scope = _mobile_push_scope_for_session(session)
        if push_scope is None:
            return
        origin = params.get("origin")
        identity = getattr(current_transport(), "auth_identity", None)
        from gateway.session_identity import authenticated_principal_digest as _principal_digest, is_authenticated_identity as _is_authenticated_identity
        if isinstance(origin, dict) and _is_authenticated_identity(identity):
            try:
                service.store.set_origin(push_scope, _principal_digest(identity),
                                         installation_id=origin.get("installation_id"),
                                         connection_id=origin.get("connection_id"))
                if status in {"streaming", "queued"}:
                    session["_mobile_push_origin_turns"] = [
                        *(session.get("_mobile_push_origin_turns") or ()), (time.monotonic(), "phone")
                    ]
                return
            except ValueError:
                pass  # a malformed origin is not a phone: clear rather than keep a stale one
        if params.get("_mobile_scope_params") is not None:
            if status in {"streaming", "queued"}:
                session["_mobile_push_origin_turns"] = [
                    *(session.get("_mobile_push_origin_turns") or ()), (time.monotonic(), "phone")
                ]
            return
        if status in {"streaming", "queued"}:
            session["_mobile_push_origin_turns"] = [
                *(session.get("_mobile_push_origin_turns") or ()), (time.monotonic(), "desktop")
            ]
        service.store.set_origin(push_scope)
    except Exception as error:
        logger.warning("mobile push origin unavailable (%s)", type(error).__name__)


def _mobile_push_session_runs():
    """Session-only liveness is cheap enough for each heartbeat maintenance pass."""
    sessions = list(_sessions.values())
    held = {s.get("_mobile_push_run_id") for s in sessions if s.get("_mobile_push_run_id")}
    running = {s.get("_mobile_push_run_id") for s in sessions if s.get("_mobile_push_run_id") and s.get("running")}
    return held, running


def _mobile_push_live_runs():
    """Include sessionless attention only on the bounded orphan-sweep cadence."""
    held, running = _mobile_push_session_runs()
    service = _mobile_push_service()
    if service is not None:
        # Sessionless host setup has no chat runtime to hold its short-lived projection.
        from tui_gateway.mobile_push_attention import deadline
        from tui_gateway.mobile_push_payloads import AlertPreview
        with service.store._lock:
            rows = service.store._db.execute("""SELECT r.run_id, s.presentation FROM runs r
                JOIN run_state s ON s.run_id=r.run_id WHERE r.surface='connection'
                AND r.status IN ('waitingForApproval','waitingForClarification') AND s.owner=?""",
                (service.store.owner,)).fetchall()
        for row in rows:
            expires = deadline(AlertPreview.from_json(row["presentation"]))
            if expires is not None and expires > time.time():
                held.add(row["run_id"])
                running.add(row["run_id"])
    return held, running


def register(server):
    bind_module(globals(), server, skip=("_",))
    server._MOBILE_METHODS = tuple(dict.fromkeys(
        (*server._MOBILE_METHODS, *_MOBILE_PUSH_METHODS, "session.stream.snapshot", "prompt.suggestion.shown")
    ))
    # Resume a persisted outbox when this existing backend starts, before any new events.
    service = server._mobile_push_service()
    if service is not None:
        service.live_runs = server._mobile_push_session_runs
        service.reconcile_runs = server._mobile_push_live_runs
