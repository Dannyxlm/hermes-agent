"""Branch (session.branch / session.branch_whole) helpers (``methods_session`` split).

Moved verbatim from ``tui_gateway/methods_session.py`` (file-line ratchet, #66663 CI repair):
the bodies close over server.py globals through ``method_ctx.bind_module`` exactly as before —
publication still runs from the parent's ``register()``.
"""

import contextlib
import threading
import time
import typing
import weakref

from .method_ctx import HandlerRegistry, bind_module

if typing.TYPE_CHECKING:
    # Installed by bind_module into the same namespace as methods_session.
    from tui_gateway import methods_session, model_switch, server, session_registry, session_workdir

    _ok = server._ok
    logger = server.logger
    _sessions = server._sessions
    _sessions_lock = server._sessions_lock
    _SavedBranch = server._SavedBranch
    _idempotency_keys = server._idempotency_keys
    _IDEMPOTENCY_KEY_TTL = server._IDEMPOTENCY_KEY_TTL
    _session_info = server._session_info
    _init_session = session_registry._init_session
    _unregister_session_notify = session_registry._unregister_session_notify
    _session_cwd = session_workdir._session_cwd
    _str_param = methods_session._str_param
    _launch_home = server._launch_home
    current_transport = server.current_transport
    Path = server.Path
    _session_profile_runtime_scope = model_switch._session_profile_runtime_scope

_registry = HandlerRegistry()
_SESSION_RETRY_GATES = weakref.WeakValueDictionary()


def _session_retry_key(params: dict, profile_home, parent_id: str | None) -> tuple[str, str, str, str] | None:
    """A retry can change verb or connection. Two logins can share the same machine owner."""
    key = _str_param(params, "idempotency_key")
    if not key:
        return None
    from gateway.session_identity import authenticated_principal_digest, is_authenticated_identity
    identity = getattr(current_transport(), "auth_identity", None)
    caller = authenticated_principal_digest(identity) if isinstance(identity, dict) and is_authenticated_identity(identity) else ""
    return str(Path(profile_home or _launch_home()).resolve()), parent_id or "", caller, key


@contextlib.contextmanager
def _session_retry(key):
    """Serialize first attempts through seed/build. Wait outside the registry and parent locks.

    The callers own the only strong references to a gate. Exiting on an error or cancellation
    releases the waiter to recheck the registry. Each verb still builds its own reply.
    """
    if key is None:
        yield None
        return
    with _sessions_lock:
        gate = _SESSION_RETRY_GATES.get(key)
        if gate is None:
            gate = _SESSION_RETRY_GATES[key] = threading.Lock()
    with gate:
        with _sessions_lock:
            now = time.time()
            expired = [k for k, (_, ts) in _idempotency_keys.items() if now - ts > _IDEMPOTENCY_KEY_TTL]
            for k in expired:
                _idempotency_keys.pop(k, None)
            target, _ = _idempotency_keys.get(key, (None, 0.0))
            if isinstance(target, _SavedBranch):
                _idempotency_keys[key] = (target, now)
                existing = target
            elif target is not None and (child := _sessions.get(target)) is not None:
                _idempotency_keys[key] = (target, now)
                existing = target, child
            else:
                _idempotency_keys.pop(key, None)
                existing = None
        if existing is None:
            yield None
            return
    yield existing


def _publish_session_retry(key, sid, *, title=None):
    """Only a registered child that finished its seed/build can answer a retry."""
    if key is None:
        return
    with _sessions_lock:
        if (child := _sessions.get(sid)) is not None:
            _idempotency_keys[key] = (sid, time.time())
            if title is not None:
                child["branch_title"] = title


# ── session.branch ───────────────────────────────────────────────────
def _branch_title(db, parent_key: str) -> str:
    """Next title in the parent's lineage (mirrors the TUI /branch naming)."""
    with _persistence_for(db) as persistence:
        current = persistence.sessions.get_title(parent_key) or "branch"
        return persistence.sessions.next_title_in_lineage(current)


def _visible_branch_history(messages) -> list:
    """user/assistant rows with visible text, as FULL copies (reasoning + timeline-marker tags survive)."""
    return [dict(message) for message in messages or []
            if isinstance(message, dict) and message.get("role") in {"user", "assistant"}
            and _coerce_message_text(message.get("content")).strip()]


def _rollback_branch_registration(sid: str, key: str, agent) -> None:
    """Drop our incomplete registration before releasing the build scope. Never end the saved row."""
    with _sessions_lock:
        child = _sessions.get(sid)
        if (not child or child.get("agent") is not agent or child.get("session_key") != key
                or child.get("running") or child.get("inflight_turn") or child.get("active_session_lease")):
            return
        _sessions.pop(sid)
    if (stop := child.get("_notif_stop")) is not None:
        stop.set()
    with contextlib.suppress(Exception):
        if not child.get("_lease_taken_over"):
            _unregister_session_notify(key, child)
    with contextlib.suppress(Exception):
        agent.close()


def _build_branch_agent(session: dict, new_sid: str, new_key: str, history: list, source: str):
    """Build + register the branched agent in the parent's profile; the DEDICATED db handle is ours until
    ``_transfer_db_to_agent`` (released here on failure)."""
    parent_home = session.get("profile_home")
    parent_user_id = _session_auth_user_id(session)
    branch_db, branch_owns_db = _profile_session_db(parent_home) if parent_home else (None, False)
    branch_persistence = _persistence_beside(branch_db)
    try:
        with _profile_build_scope(parent_home):
            agent = _make_agent_in_context(new_sid, new_key, session_db=branch_db, persistence=branch_persistence,
                                           platform_override=source,
                                           cwd_override=_session_cwd(session),
                                           context_cwd_is_launch_artifact=_context_cwd_is_launch_artifact(session),
                                           auth_user_id=parent_user_id)
            try:
                _init_session(new_sid, new_key, agent, list(history), cols=session.get("cols", 80),
                              cwd=_session_cwd(session), session_db=branch_db, source=source, profile_home=parent_home,
                              explicit_cwd=bool(session.get("explicit_cwd")))
            except BaseException:
                _rollback_branch_registration(new_sid, new_key, agent)
                raise
            _transfer_db_to_agent(agent, branch_db)
            branch_owns_db, branch_persistence = False, None
        if new_sid in _sessions:
            _sessions[new_sid]["active_session_lease"] = None  # claimed lazily on the first turn
            _sessions[new_sid]["auth_user_id"] = parent_user_id
            # The parent's STORED key: the idempotent-hit reply for a retried
            # session.branch answers the same ``parent`` as the fresh path, and
            # later readers (lineage, retry) get the linkage from the runtime.
            _sessions[new_sid]["parent_session_id"] = session.get("session_key")
        return agent
    finally:
        if branch_owns_db and branch_db is not None:
            _release_db(branch_db)
        _release_persistence(branch_persistence)


_BRANCH_COPY_FIELDS = (
    "reasoning", "reasoning_content", "reasoning_details", "codex_reasoning_items", "codex_message_items",
    # Timeline markers ride as role=user; untagged they become bare user turns after a restart, corrupting
    # the truncate ordinal address space.
    "display_kind", "display_metadata",
    # Branch copies are history, not new activity: keep the parent's timestamps.
    "timestamp")


# Stop-gate reasons that stamp an answer the same turn continued past (``_append_interim_answer``,
# the kanban guard): such a row is an interim reply, not the turn's last one.
_INTERIM_FINISH_REASONS = frozenset({
    "incomplete", "verification_required", "background_completion_pending", "verify_hook_continue",
    "kanban_terminal_required"})


def _completed_turn(message: dict) -> bool:
    """Whether *message* ends a completed turn: an assistant reply nothing continues past, or a
    standalone compaction summary (``role=user``, hidden, no live merged user turn), which is the whole
    transcript a freshly compressed continuation starts with. Any other hidden row is model-facing
    scaffolding (a held or rewritten answer) and never a boundary."""
    if message.get("display_kind") == "hidden":
        return message.get("role") == "user" and bool(message.get("_compressed_summary"))
    return (message.get("role") == "assistant" and not message.get("tool_calls")
            and message.get("finish_reason") not in _INTERIM_FINISH_REASONS)


def _completed_turn_prefix(history: list) -> list:
    """*history* through its last completed turn, or empty when no turn has completed: an in-flight
    turn is not part of a whole-session branch."""
    for index in range(len(history) - 1, -1, -1):
        if _completed_turn(history[index]):
            return history[:index + 1]
    return []


def _parent_turn_live(parent_session_id: str, persistence) -> bool:
    """Whether a branch's parent has a turn in flight: a session this process is running, or a turn
    lease its store holds (a session another process runs). The lease lives on the conversation's
    compression ROOT, so a compressed tip's own id alone does not see it."""
    ids = {str(parent_session_id)}
    if persistence is not None:
        with contextlib.suppress(Exception):  # ty: ignore[unresolved-reference]
            root = persistence.lineage.conversation_root(parent_session_id)
            if root:
                ids.add(str(root))
    with _sessions_lock:  # ty: ignore[unresolved-reference]
        if any(record.get("session_key") in ids and record.get("running")
               for record in _sessions.values()):  # ty: ignore[unresolved-reference]
            return True
    if persistence is None:
        return False
    try:
        return bool(ids & {str(sid) for sid in persistence.coordination.list_active_turn_lease_ids()})
    except Exception:  # health: allow BLE001 -- a lease read must not fail the branch (the unleased copy is complete)
        return False


def _branch_parent_history(display_history: list, parent_session_id: str, persistence) -> list:
    """The parent's rows a stored whole-session branch copies. A live parent's turn is still writing, so
    the child stops at its last completed turn (HADESK-1042), the rollback the canonical branch boundary
    applies: it never seeds an in-flight prompt, a held answer or an interim answer."""
    history = _visible_branch_history(display_history)
    return _completed_turn_prefix(history) if _parent_turn_live(parent_session_id, persistence) else history


def _branch_source_history(db, session: dict, old_key: str) -> list:
    """Rows a branch copies: the persisted DISPLAY projection reconciled with live memory (live history is
    the MODEL projection — post-compaction summary + tail — the child would lose every archived turn)."""
    with session["history_lock"]:
        in_memory_history = [
            dict(msg) for msg in list(session.get("display_history_prefix") or []) + list(session.get("history", []))
            if isinstance(msg, dict)]
    history = None
    with _persistence_for(db) as persistence:
        if persistence is not None:
            try:
                display_history = [m.as_openai_message()
                                   for m in persistence.messages.read_resume_conversations(old_key).display]
                history = _visible_branch_history(_reconcile_display_with_live(display_history, in_memory_history))
            except Exception:
                logger.debug("branch display projection read failed", exc_info=True)
    return history or _visible_branch_history(in_memory_history)


def _branch_live(rid, params: dict, session: dict, *, omit_messages: bool = False) -> dict:
    idem_key = _session_retry_key(params, session.get("profile_home"), session.get("session_key"))
    with _session_retry(idem_key) as existing:
        if existing is None:
            return _branch_live_once(rid, params, session, idem_key, omit_messages=omit_messages)
    if isinstance(existing, _SavedBranch):
        return existing.error(rid)
    existing_sid, child = existing
    with _session_profile_runtime_scope(child, hydrate_secrets=False):
        return _ok(rid, _branch_idempotent_hit(existing_sid, child, omit_messages))


def _branch_live_once(rid, params: dict, session: dict, idem_key, *, omit_messages: bool) -> dict:
    # Write into the parent's profile-scoped state.db; the launch handle would orphan rows.
    with _session_db(session) as db:
        if db is None:
            return _db_unavailable_error(rid, code=5008)
        old_key = session["session_key"]
        history = _branch_source_history(db, session, old_key)
        if params.get("count") is None:
            # Whole-session branch of a live turn: copy through the last completed assistant reply,
            # the same rollback the canonical branch boundary applies (HADESK-1042). The turn can be
            # leased by ANOTHER process on this conversation's compression root, so the runtime's
            # `running` flag alone is not enough.
            with _persistence_for(db) as persistence:  # ty: ignore[unresolved-reference]
                if session.get("running") or _parent_turn_live(old_key, persistence):
                    history = _completed_turn_prefix(history)
        if not history:
            return _err(rid, 4008, "nothing to branch — send a message first")
        if isinstance(count := params.get("count"), int) and count > 0:
            history = history[:count]
        new_key, new_sid, source = _new_session_key(), uuid.uuid4().hex[:8], _session_source(session)
        try:
            title = params.get("name", "") or _branch_title(db, old_key)
            home = session.get("profile_home")
            _persist_branch(db, new_key, old_key, title, history, source=source,
                            cwd=None if _is_remote_launch_cwd(session) else _session_cwd(session),
                            profile_name=profile_name_for_home(home) or _current_profile_name(),
                            model=_session_default_route(session)[0], copy_fields=_BRANCH_COPY_FIELDS,
                            title_source="user" if params.get("name") else "derived",
                            user_id=_session_auth_user_id(session))
        except Exception as e:
            logger.debug("Failed to persist the branch child", exc_info=True)
            return _err(rid, 5008, f"branch failed: {e}")
    try:
        agent = _build_branch_agent(session, new_sid, new_key, history, source)
    except BaseException as exc:
        # A retry must not copy the transcript again, even if initialization was cancelled.
        saved = _SavedBranch(new_key)
        if idem_key is not None:
            with _sessions_lock:
                _idempotency_keys[idem_key] = (saved, time.time())
        if not isinstance(exc, Exception):
            raise
        logger.debug("Failed to initialize the persisted branch agent", exc_info=True)
        return saved.error(rid)
    _publish_session_retry(idem_key, new_sid, title=title)
    with _session_profile_runtime_scope(session, hydrate_secrets=False):
        info = _session_info(agent, _sessions.get(new_sid))
    response = {"session_id": new_sid, "stored_session_id": new_key, "title": title, "parent": old_key,
                "message_count": len(history), "info": info}
    if omit_messages:
        response["messages_omitted"] = True
    else:
        response["messages"] = _history_to_messages(history, profile_home=session.get("profile_home"))
    return _ok(rid, response)


def _branch_idempotent_hit(existing_sid: str, session: dict, omit_messages: bool) -> dict:
    """The SAME result shape a fresh ``_branch_live`` returns for the existing child."""
    history = session.get("history") or []
    key = session.get("session_key") or ""
    response = {"session_id": existing_sid, "stored_session_id": key,
                "title": session.get("branch_title") or _branch_title_for(session),
                "parent": session.get("parent_session_id"), "message_count": len(history),
                "info": _fallback_session_info(session)}
    if omit_messages:
        response["messages_omitted"] = True
    else:
        response["messages"] = _history_to_messages(history, profile_home=session.get("profile_home"))
    return response


def _branch_title_for(session: dict) -> str:
    """The child's persisted title from its stored row, best-effort."""
    with contextlib.suppress(Exception):
        with _session_db(session) as db, _persistence_for(db) as persistence:
            if persistence is not None:
                return persistence.sessions.get_title(session.get("session_key") or "") or ""
    return ""


def register(server) -> None:
    """Publish this module's helpers onto ``server`` (rebound to its globals)."""
    bind_module(globals(), server, skip=("_",))
