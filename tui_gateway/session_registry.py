"""TUI session_registry seam; functions bind to the server namespace at registration."""

from __future__ import annotations

import re
import threading
import typing

from .method_ctx import bind_module
from .resume import read_with_retry as _resume_read_with_retry, resume_with_prefix as _resume_with_prefix

if typing.TYPE_CHECKING:
    from tui_gateway import server

    _sessions = server._sessions
    _profile_home = server._profile_home
    _session_project_info = server._session_project_info
    _emit_approval_request = server._emit_approval_request


def _wait_agent(session: dict, rid: str, timeout: float = 30.0) -> dict | None:
    ready = session.get("agent_ready")
    if ready is not None and not ready.wait(timeout=timeout):
        return _err(rid, 5032, AGENT_STILL_STARTING)
    return _err(rid, 5032, err) if (err := session.get("agent_error")) else None


# The deferred prompt path waits in short slices so a cancel is honored promptly and a slow
# build is reported to the client exactly once.
_AGENT_BUILD_WAIT_SLICE = 5.0
_AGENT_BUILD_SLOW_NOTICE_AFTER = 30.0
_AGENT_BUILD_SLOW_NOTICE_KEY = "agent-build-slow"


def _agent_build_wait_cap() -> float:
    """Seconds a submitted prompt waits for the deferred build before failing; ``agent.build_wait_timeout``
    overrides the 600s default (raise it for many slow MCP servers / high-latency provider metadata)."""
    with contextlib.suppress(Exception):
        raw = (_load_cfg().get("agent") or {}).get("build_wait_timeout")
        if raw is not None and float(raw) > 0:
            return float(raw)
    return 600.0


def _wait_agent_for_prompt(session: dict, rid: str, sid: str) -> dict | None:
    """Patient ``_wait_agent`` for deferred prompt.submit: the client already got ``streaming`` and the
    first message IS the turn, while a cold build routinely outlives the flat 30s ceiling (timing out
    silently discarded it). Waits in short slices (cancel honored promptly), notifies once (keyed) past
    ``_AGENT_BUILD_SLOW_NOTICE_AFTER``, fails only on a dead build thread or the bounded cap.
    Returns None on success OR cancel mid-wait (the caller's cancel branch owns that messaging).

    The flat 30s ``_wait_agent`` ceiling was a message-eating cliff (#63078): ``prompt.submit`` has already
    returned ``{"status": "streaming"}``, the user's first message IS the turn in flight, and the deferred
    agent build (MCP discovery with per-server retry backoff, synchronous model-metadata HTTP, skills
    scanning) routinely outlives 30 seconds on cold starts. On timeout the old path emitted an error EVENT
    and returned without ever calling ``_run_prompt_submit`` — the first message was permanently discarded
    while the build finished successfully in the background, leaving the blank first session.
    """
    ready = session.get("agent_ready")
    if ready is None:
        return None
    start, cap, notified_slow = time.monotonic(), _agent_build_wait_cap(), False
    while not ready.wait(timeout=_AGENT_BUILD_WAIT_SLICE):
        with session["history_lock"]:
            cancelled = session.get("_turn_cancel_requested") or not session.get("running")
        if cancelled:
            return None
        waited = time.monotonic() - start
        if waited >= cap:
            return _err(rid, 5032, f"agent initialization timed out after {int(waited)}s — "
                        "your message was not sent; retry once the session is ready")
        build_thread = session.get("_agent_build_thread")
        if build_thread is not None and not build_thread.is_alive() and not ready.is_set():
            # _build's finally guarantees ready.set(); dead thread + unset ready = died hard.
            return _err(rid, 5032, session.get("agent_error") or "agent initialization failed before completing")
        if not notified_slow and waited >= _AGENT_BUILD_SLOW_NOTICE_AFTER:
            notified_slow = True  # one keyed, replace-in-place notice (toast / status bar)
            _emit("notification.show", sid, {
                "text": "Still starting the agent (tool discovery / model setup) — your message will be sent as soon as it's ready.",
                "level": "info", "kind": "agent", "ttl_ms": None,
                "key": _AGENT_BUILD_SLOW_NOTICE_KEY, "id": _AGENT_BUILD_SLOW_NOTICE_KEY})
    if notified_slow:
        _emit("notification.clear", sid, {"key": _AGENT_BUILD_SLOW_NOTICE_KEY})
    return _err(rid, 5032, err) if (err := session.get("agent_error")) else None


def _bind_build_profile_scopes(profile_home: str | None):
    """Bind a session profile's HERMES_HOME / secret / terminal scopes for an agent build, as one change;
    returns its token. ``None`` is the launch profile: its own launch-env secret scope (live env while
    single-profile, frozen once multiplexing is active — a hosted-room turn for a default member
    otherwise died at build with ``UnscopedSecretError`` because the launch profile was treated as
    "no scope"). Fail-open (the build must not die on a scope helper): if the secrets cannot be built,
    the profile is still bound with an empty secret scope, so its home and terminal policy (a
    malformed one is a refusal scope) apply and the launch profile's secrets never do."""
    with contextlib.suppress(Exception):
        return _profile_runtime_scope_tokens(profile_home)
    if not profile_home:
        return None
    from agent.runtime_scope import bind_state, scope_for_profile
    with contextlib.suppress(Exception):
        return bind_state(scope_for_profile(profile_home), secrets={})
    return None


def _release_build_profile_scopes(scopes) -> None:
    with contextlib.suppress(Exception):
        _release_profile_runtime_scope_tokens(scopes)


def _deferred_build_agent_kwargs(current: dict, session_db) -> dict:
    """_make_agent kwargs for a deferred (first-prompt) build. A lazy-resumed (watch) session carries the
    stored conversation id so the upgrade continues it; a cold deferred resume restores the full persisted
    runtime identity (like the eager resume's overrides splat) so the build can't drop the provider. No
    stored runtime, or an unroutable provider → this session's picked model/effort/tier, else the default."""
    kw = {"session_db": session_db, "context_cwd_is_launch_artifact": _context_cwd_is_launch_artifact(current),
          "platform_override": _session_source(current), "cwd_override": _session_cwd(current)}
    if resume_sid := current.get("resume_session_id"):
        kw["session_id"] = resume_sid
    resume_overrides = current.get("resume_runtime_overrides")
    if isinstance(resume_overrides, dict) and resume_overrides and _overrides_have_routable_provider(resume_overrides):
        kw.update(resume_overrides)
    else:
        if override := current.get("model_override"):
            kw["model_override"] = override
        kw.update({k: v for k, v in (("reasoning_config_override", current.get("create_reasoning_override")),
                                     ("service_tier_override", current.get("create_service_tier_override")))
                   if v is not None})
    return kw


def _register_session_notify(sid: str, key: str, agent) -> bool:
    """Check the live entry and publish this registration under the notifier's lock only."""
    from approval.gate import gateway_notify_slot, register_gateway_notify

    def notify(data):
        _emit_approval_request(sid, data)

    with gateway_notify_slot(key):
        session = _sessions.get(sid)
        if (not session or session.get("_lease_taken_over") or session.get("_finalized")
                or session.get("agent") is not agent or session.get("session_key") != key):
            return False
        notify.individual_schedule_cards = _session_is_legacy_mobile(session)
        session["_gateway_notify_cb"] = notify
        register_gateway_notify(key, notify)
        return True


def _unregister_session_notify(key: str, session: dict) -> None:
    """A replacement can claim this key while the previous session finishes closing."""
    from approval.gate import gateway_notify_slot, unregister_gateway_notify

    with gateway_notify_slot(key) as current:
        if current is session.get("_gateway_notify_cb"):
            unregister_gateway_notify(key)


def _wire_session_agent(sid: str, key: str, agent) -> bool:
    """Post-build wiring; returns whether the approval notify got registered. Approval prompts route to the
    client; the self-improvement "💾 …" summary is emitted as review.summary (no print surface), honoring
    display.memory_notifications."""
    notify_registered = False
    with contextlib.suppress(Exception):
        from approval.gate import load_permanent_allowlist
        notify_registered = _register_session_notify(sid, key, agent)
        load_permanent_allowlist()
    _wire_callbacks(sid)
    with contextlib.suppress(Exception):  # bare agents without the attribute must not break startup
        agent.background_review_callback = lambda message, _sid=sid: _emit("review.summary", _sid, {"text": str(message)})
        agent.memory_notifications = _load_memory_notifications()
    return notify_registered


def _start_session_services(sid: str, key: str, current: dict) -> None:
    """Start the notification poller, not a conversation boundary.

    Eager resume and deferred agent rebuilds both enter here with the same stored id.
    Explicit /new owns reset hooks and its old/new session identities.
    """
    with _sessions_lock:
        if (rec := _sessions.get(sid)) is not None:
            # An agent rebuild re-enters here for the SAME session: stop the previous poller before
            # replacing its stop event, or the orphaned old loop keeps draining the process-global
            # completion queue (and close can only signal the newest event) — #138806.
            if (old_stop := rec.get("_notif_stop")) is not None:
                old_stop.set()
            rec["_notif_stop"] = _start_notification_poller(sid, rec)


def _await_resume_history(sid: str, current: dict) -> bool:
    """Block on a cold resume's transcript hydration; False when this record was replaced meanwhile."""
    history_ready = current.get("resume_history_ready")
    if history_ready is None:
        return True
    if not history_ready.wait(timeout=300.0):
        raise TimeoutError("session history hydration timed out")
    if history_error := current.get("resume_history_error"):
        raise RuntimeError(str(history_error))
    with _sessions_lock:
        return _sessions.get(sid) is current


def _attach_built_agent(sid: str, current: dict, agent) -> bool:
    """Attach a freshly built agent to its live record (session DB row deferred to first run_conversation()).
    False when ``session.close`` popped this record mid-build: teardown saw ``agent=None`` and closed
    nothing, so the caller owns closing the orphan (#49852)."""
    # Bot Mode gate hint: the DB title lands post-first-turn but the system prompt builds at turn START.
    if _title_hint := str(current.get("pending_title") or "").strip():
        agent._session_title_hint = _title_hint
    # Under the same lock session.close takes to pop the record: no window between "still live" and "attached".
    with _sessions_lock:
        if _sessions.get(sid) is not current:
            return False
        current["agent"] = agent
        current["agent_error_surface"] = None
    # A workspace move can land while construction is still in flight.
    _register_session_cwd(current)
    _session_todo_state(current)
    # Baseline for the per-turn config sync (profile home override still active).
    current["config_model_seen"] = _config_model_target()
    return True


def _announce_built_agent(sid: str, key: str, current: dict, agent) -> None:
    """Post-wiring tail of a build: credits seed, session services, session.info, late MCP catch-up."""
    # Credits notices at session OPEN (notice_callback already wired) so depletion warnings show at "ready".
    with contextlib.suppress(Exception):
        from agent.credits_tracker import seed_credits_at_session_start
        seed_credits_at_session_start(agent)
    _start_session_services(sid, key, current)
    info = _session_info(agent, current)
    if cfg_warn := _probe_config_health(_load_cfg()):
        info["config_warning"] = cfg_warn
        logger.warning(cfg_warn)
    _emit("session.info", sid, info)
    _schedule_mcp_late_refresh(sid, agent)  # servers slower than the bounded discovery wait land here


def _finish_agent_build(sid: str, key: str, current: dict, *, notify_registered: bool, scopes, session_db,
                        persistence=None) -> None:
    """Release build scopes and settle ownership of the late notify registration + dedicated db handle (and the
    storage interface handle beside it)."""
    if scopes is not None:
        _release_build_profile_scopes(scopes)
    # Reaped after the agent was attached: _attach_worker closed the worker; only a late notify
    # registration can still leak (session.close unregistered before _build registered).
    with _sessions_lock:
        replaced = _sessions.get(sid) is not current
    if replaced and notify_registered:
        with contextlib.suppress(Exception):
            _unregister_session_notify(key, current)
    # Dedicated profile handle: hand it to the agent that will be torn down, else close it (build
    # failed, or `replaced`: this agent is discarded and _teardown_session never reaches it).
    if session_db is not None and not _transfer_db_to_agent(None if replaced else current.get("agent"), session_db):
        with contextlib.suppress(Exception):
            session_db.close()
        _release_persistence(persistence)


def _start_agent_build(sid: str, session: dict) -> None:
    """Start building the real AIAgent for a TUI session, once. Deferred until the first prompt (or any
    command needing the agent) so the composer isn't blocked on tool discovery / model metadata;
    the ready/error event contract is unchanged."""
    ready = session.get("agent_ready")
    if ready is None:
        return
    # A lazy watch session spectating an in-flight child must stay lazy so the subagent live-mirror keeps
    # flowing (it bails once agent is set); incidental RPCs via _sess() would upgrade it mid-stream.
    if session.get("lazy") and _child_run_active(
            str(session.get("session_key") or ""), session.get("profile_home") or None):
        return
    with session.setdefault("agent_build_lock", threading.Lock()):
        if ready.is_set() or session.get("agent_build_started"):
            return
        session["agent_build_started"] = True
        session.pop("lazy", None)  # now genuinely mid-construction: restore the "still starting" eviction exemption
    key = session["session_key"]

    def _build() -> None:
        with _sessions_lock:
            current = _sessions.get(sid)
        if current is None:
            # Closed/reaped before the build started: nothing will ever attach an agent to this
            # record, yet ``agent_ready`` must be set so a prompt waiting on it fails instead of hanging.
            session["agent_error"] = AGENT_BUILD_ABANDONED
            session["agent_error_surface"] = None
            ready.set()
            return
        notify_registered, scopes, session_db, persistence = False, None, None, None
        profile_home = current.get("profile_home")
        try:
            # Before the profile's scope is bound or its MCP servers are started: ``AIAgent`` refuses
            # a profile a plugin runs elsewhere, but only after discovery has spawned them.
            from hermes_cli.profiles_run_elsewhere import require_home_runs_here
            require_home_runs_here(profile_home or None)
            if not _await_resume_history(sid, current):
                # Replaced mid-build: the finally still sets ``agent_ready`` with ``agent`` None, so record
                # why — a turn admitted against this record refuses with the real reason (#111531).
                current["agent_error"] = AGENT_BUILD_ABANDONED
                current["agent_error_surface"] = None
                return
            tokens = _set_session_context(key, cwd=_session_cwd(current))
            # Global-remote: bind the session profile's HERMES_HOME and hand the agent that profile's db —
            # DEDICATED and ours until _transfer_db_to_agent in the finally; FAIL CLOSED rather than
            # binding the launch DB and bleeding rows into the wrong state.db.
            scopes = _bind_build_profile_scopes(profile_home)
            if profile_home:
                session_db = _open_profile_session_db(profile_home)
                persistence = _persistence_beside(session_db)
            try:
                from tui_gateway.entry import ensure_mcp_discovery_started
                ensure_mcp_discovery_started()
            except Exception:
                logger.warning("MCP discovery startup failed", exc_info=True)
            try:
                agent = _make_agent(sid, key, persistence=persistence, **_deferred_build_agent_kwargs(current, session_db))
            finally:
                _clear_session_context(tokens)
            # Attach atomically against session teardown: ``session.close`` may have popped this
            # session while the expensive build was in flight, in which case teardown could not close
            # an agent that did not exist yet. Release the orphan immediately and do not keep wiring
            # workers/callbacks for a dead session (#49852).
            if not _attach_built_agent(sid, current, agent):
                # Same contract as the replaced-before-attach exit above: a turn admitted against
                # this record must refuse with the real reason rather than a generic missing agent.
                current["agent_error"] = AGENT_BUILD_ABANDONED
                current["agent_error_surface"] = None
                with contextlib.suppress(Exception):
                    if hasattr(agent, "close"):
                        agent.close()
                return
            # No eager slash-worker pre-warm (slash.exec spawns on demand): each worker forks the full stdio
            # MCP fleet, and live-transport sessions are never reaped, so fleets would accumulate.
            notify_registered = _wire_session_agent(sid, key, agent)
            _announce_built_agent(sid, key, current, agent)
        except (Exception, ConfigBackendUnavailable) as e:  # health: allow BLE001 -- reported as agent_error + error event
            from agent.auxiliary_unavailable import ProviderNotConfiguredError
            from agent.error_surface import build_error_surface_from_exception
            current["agent_error"] = str(e)
            # The client shows only the message; without this line a backend serving several profiles
            # keeps no trace of which profile's chat could not start, or why (#162590, #159884).
            logger.warning("agent build failed sid=%s profile_home=%s: %s",  # ty: ignore[unresolved-reference]
                           sid, profile_home or "<launch>", e,
                           exc_info=not isinstance(e, ProviderNotConfiguredError))
            surface = None if isinstance(e, ProviderNotConfiguredError) else build_error_surface_from_exception(e)
            auth_or_provider_surface = surface if isinstance(surface, dict) and surface.get("layer") in ("auth", "provider") else None
            current["agent_error_surface"] = auth_or_provider_surface
            # A client can route "no provider is set up" to its setup flow instead of a dead-end
            # error toast — but only if it can tell. The sentence is for the reader, the code is
            # for the client; older clients keep matching the text.
            _emit("error", sid, {
                "message": agent_init_failed_message(e),
                **({"code": "provider_not_configured"} if isinstance(e, ProviderNotConfiguredError) else {}),
                **({"error_surface": auth_or_provider_surface} if auth_or_provider_surface is not None else {})})
        finally:
            _finish_agent_build(
                sid, key, current, notify_registered=notify_registered, scopes=scopes, session_db=session_db,
                persistence=persistence)
            ready.set()

    build_thread = threading.Thread(target=_build, daemon=True)
    # _wait_agent_for_prompt handle: dead thread + unset agent_ready = died hard; waiters must not sit out the cap.
    session["_agent_build_thread"] = build_thread
    build_thread.start()


def _sess_nowait(params, rid):
    sid = params.get("session_id") or ""
    s = _sessions.get(sid)
    if s:
        return (s, None)
    # Stale runtime id (reaped/evicted/TTL): the client should session.resume the STORED id. Logged so
    # "message vanished" reads as "arrived and was rejected".
    logger.warning("session-scoped RPC rejected: method=%s session_id=%r not in memory "
                   # A session-scoped RPC hit a runtime id the gateway no longer holds (detached on WS
                   # disconnect and orphan-reaped, LRU-evicted, or torn down after an idle TTL). The client
                   # is expected to recover via session.resume on the STORED session id, but a plain
                   # stale-id send leaves no trace anywhere when the resume never fires — every RPC in this
                   # class returned a silent 4001. Log it so a "message vanished" report is diagnosable as
                   # "request arrived and was rejected" instead of "request never arrived" (see #90428).
                   "(detached/reaped runtime; client should resume the stored session), rid=%r",
                   _current_rpc_method.get() or "?", sid, rid)
    return (None, _err(rid, 4001, "session not found"))


def _sess(params, rid):
    s, err = _sess_building(params, rid)
    return (None, err) if err else (s, _wait_agent(s, rid))


def _sess_building(params, rid):
    """Resolve a session and warm its agent build WITHOUT waiting — for the attach RPCs (image/file/pdf,
    clipboard.paste, image.detach), which only touch creation-time fields and run inline on the socket
    reader thread, where waiting on a cold build stalled every RPC behind it ("text is instant, images hang")."""
    s, err = _sess_nowait(params, rid)
    if not err:
        _start_agent_build(params.get("session_id") or "", s)
    return (None, err) if err else (s, None)

def _init_session(
    sid: str, key: str, agent, history: list, cols: int = 80, cwd: str | None = None,
    session_db=None, source: str | None = None, profile_home: str | None = None,
    explicit_cwd: bool = False):
    now = time.time()
    with _sessions_lock:
        _sessions[sid] = {
            "agent": agent, "session_key": key, "history": history, "history_lock": threading.Lock(),
            "history_version": 0, "inflight_turn": None, "created_at": now, "last_active": now,
            "running": False, "attached_images": [], "image_counter": 0, "cwd": cwd or _completion_cwd(),
            "explicit_cwd": bool(explicit_cwd), "cols": cols, "slash_worker": None,
            "show_reasoning": _load_show_reasoning(), "source": _resolve_session_source(source),
            "tool_progress_mode": _load_tool_progress_mode(), "edit_snapshots": {}, "tool_started_at": {},
            # Profile-scoped HERMES_HOME (None = launch); SessionBranch copies the parent's (same state.db).
            "profile_home": profile_home,
            # In-session /model switch, honored on rebuild (/new, resume) — never leaks to siblings via env vars.
            "model_override": None,
            # Async events go to the transport that created the session (stdio for Ink, WS for the dashboard).
            "transport": current_transport() or _stdio_transport,
            "auth_user_id": _transport_auth_user_id(current_transport()),
        }
        _session_todo_state(_sessions[sid])
    _hydrate_session_cwd(sid, key, session_db, profile_home)
    _register_session_cwd(_sessions[sid])
    _wire_session_agent(sid, key, agent)  # no eager slash-worker pre-warm (see _start_agent_build)
    _start_session_services(sid, key, _sessions.get(sid, {}))
    _emit("session.info", sid, _session_info(agent, _sessions.get(sid, {})))
    _schedule_mcp_late_refresh(sid, agent)


_AUTO_PRUNE_NOTIFIED: dict[str, float] = {}


def _maybe_notify_auto_prune(sid: str, profile_home: str | None) -> None:
    """Low disk + auto-prune never decided: a sticky notice (TUI status line / Desktop toast) per
    profile per snooze window, on session create and cold resume. The cheap gate runs inline;
    the DB estimate runs off-thread."""
    from hermes_cli import prune_advisor
    from hermes_constants import get_hermes_home
    home = Path(profile_home) if profile_home else get_hermes_home()
    if not prune_advisor.notice_due(home, _AUTO_PRUNE_NOTIFIED):
        return
    _AUTO_PRUNE_NOTIFIED[str(home)] = time.time()

    def _work() -> None:
        advice = prune_advisor.advise(home)
        if advice is not None and prune_advisor.should_ask(home) is not None:  # not answered meanwhile
            _emit("notification.show", sid, prune_advisor.notice_payload(advice))
        else:
            _AUTO_PRUNE_NOTIFIED.pop(str(home), None)

    from agent.memory_provider import spawn_context_thread
    spawn_context_thread(_work, name="auto-prune-advice").start()


def _new_session_key() -> str:
    return new_session_id()


# Server-minted session keys are ``%Y%m%d_%H%M%S_`` + 6 hex chars (see
# ``_new_session_key``). session.resume uses this shape as the fail-closed gate
# for materializing a row for a minted-but-never-persisted key: only keys the
# server itself could have produced qualify — arbitrary strings and 8-hex
# runtime session ids (``uuid4().hex[:8]``) are rejected.
_MINTED_SESSION_KEY_RE = re.compile(r"^\d{8}_\d{6}_[0-9a-f]{6}$")


def _is_server_minted_key(value: str | None) -> bool:
    return bool(value and _MINTED_SESSION_KEY_RE.fullmatch(value))


def _any_live_session_claims_key(target: str) -> bool:
    """True if any live registry record claims this stored key (any profile).

    Fail-closed gate for minted-key materialization: a key claimed by a live
    session — even one scoped to a different profile — is owned, so an
    unscoped resume must not mint a phantom row in the launch store (#93296
    cross-profile rule: routing guesses are forbidden).
    """
    for record in list(_sessions.values()):
        if not isinstance(record, dict):
            continue
        if str(record.get("session_key") or "") == target:
            return True
    return False


def _with_checkpoints(session, fn):
    """``fn(mgr, cwd)`` under the session's profile scope: the store is ``<profile home>/checkpoints``
    (``_resolve_checkpoint_base`` reads the bound HERMES_HOME), the one the session's turns wrote to."""
    with _session_profile_runtime_scope(session, hydrate_secrets=False):
        return fn(session["agent"]._checkpoint_mgr, _session_cwd(session))


# ── Methods: session ─────────────────────────────────────────────────


def _lazy_resume_info(cwd: str, *, model: str = "", provider: str = "", profile: str | None = None) -> dict:
    """session.info for a not-yet-built session (session.create's shape); tools/skills land with the deferred build."""
    session = {"profile_home": _profile_home(profile)}
    if not model:
        model, default_provider = _session_default_route(session)
        provider = provider or default_provider
    return {
        "cwd": cwd, "branch": git_probe.branch(cwd), "project": _session_project_info(session, cwd),
        **_lazy_info_route(session, {"model": model, "provider": provider} if model else {}),
        "tools": {}, "skills": {}, "lazy": True,
        "desktop_contract": DESKTOP_BACKEND_CONTRACT, "profile_name": _response_profile_name(profile),
    }


def _deferred_session_record(
    session_key: str, *, cols: int, cwd: str, history: list, lease, source: str = "tui",
    close_on_disconnect: bool = False, display_history_prefix: list | None = None,
    profile_home: Path | None = None, lazy: bool = False, model_override=None,
    resume_runtime_overrides: dict | None = None, todo_state: dict | None = None,
    explicit_cwd: bool = False) -> dict:
    """A live-session record whose AIAgent is built later (lazy watch / cold resume) — _init_session's shape minus the agent."""
    now = time.time()
    return {
        "agent": None, "agent_error": None, "agent_error_surface": None, "agent_ready": threading.Event(), "attached_images": [],
        "close_on_disconnect": close_on_disconnect, "active_session_lease": lease, "cols": cols,
        "created_at": now, "cwd": cwd, "display_history_prefix": display_history_prefix or [],
        "edit_snapshots": {}, "explicit_cwd": bool(explicit_cwd), "history": history,
        "history_lock": threading.Lock(), "history_version": 0, "image_counter": 0,
        "inflight_turn": None, "last_active": now, "lazy": lazy, "model_override": model_override,
        "pending_title": None,
        "profile_home": str(profile_home) if profile_home is not None else None,
        "resume_runtime_overrides": resume_runtime_overrides, "resume_session_id": session_key,
        "running": False, "session_key": session_key, "show_reasoning": _load_show_reasoning(),
        "slash_worker": None, "source": source, "tool_progress_mode": _load_tool_progress_mode(),
        "tool_started_at": {}, "todo_state": todo_state,
        "transport": current_transport() or _stdio_transport,
        "auth_user_id": _transport_auth_user_id(current_transport()),
    }


_ANY_PROFILE = object()  # default: match a live session regardless of profile


def _live_profile_matches(session: dict, profile_home) -> bool:
    """True when ``session`` belongs to ``profile_home`` (None = launch profile; a record with no
    ``profile_home`` is the launch profile's). ``_ANY_PROFILE`` disables the check."""
    if profile_home is _ANY_PROFILE:
        return True
    return (session.get("profile_home") or None) == (str(profile_home) if profile_home else None)


def _claim_or_reuse_live(sid: str, session_key: str, record: dict, lease) -> tuple[str, dict] | None:
    """Register ``record`` as the live session for ``session_key`` under the resume lock, or — if a
    concurrent resume already won — release ``lease`` and return the winner for the caller to reuse."""
    # A live runtime of the same stored id under ANOTHER profile is not a winner to reuse.
    # See #100029.
    profile_home = record.get("profile_home")
    with _session_resume_lock:
        live = _find_live_session_by_key(session_key, profile_home)
        if live is not None:
            if lease is not None:
                lease.release()
            # The reap is cancelled by the guarded reuse (_reattach_refusal), not here: a rejected
            # reattach must leave an in-flight orphan interrupt polling.
            return live
        with _sessions_lock:
            _sessions[sid] = record
            _register_session_cwd(_sessions[sid])
        # A PRIOR runtime for this stored id may still be sentinel-parked with a reap Timer armed; cancel +
        # finalize it quietly so the reap doesn't broadcast session.reclaimed (storm).
        _cancel_ws_orphan_reap(sid)
        stale = _claim_parked_runtimes(session_key, keep_sid=sid, profile_home=profile_home)
    _finalize_superseded_runtimes(stale)  # slow finalization stays OUTSIDE _session_resume_lock
    return None


def _claim_parked_runtimes(session_key: str, *, keep_sid: str, profile_home=_ANY_PROFILE) -> list[tuple[str, dict]]:
    """Claim sentinel-parked stale runtimes of ``session_key`` for supersession: cancel their orphan-reap
    Timer and pop them here (under the caller's _session_resume_lock); the caller finalizes after release."""
    stale: list[tuple[str, dict]] = []
    with _sessions_lock:
        candidates = [
            (old_sid, old) for old_sid, old in list(_sessions.items())
            if old_sid != keep_sid and not old.get("_finalized")
            and _session_lookup_key(old, fallback=old_sid) == session_key
            and _live_profile_matches(old, profile_home) and old.get("transport") is _detached_ws_transport]
    for old_sid, _old in candidates:
        _cancel_ws_orphan_reap(old_sid)
        if (popped := _pop_session_by_id(old_sid)) is not None:
            stale.append((old_sid, popped))
    return stale


def _finalize_superseded_runtimes(stale: list[tuple[str, dict]]) -> None:
    """end_reason ``superseded_by_resume`` is deliberately NOT in _RECLAIM_END_REASONS (no ``session.reclaimed``
    broadcast → no reap->broadcast->resume loop) but IN _RECOVERABLE_END_REASONS (Bot Chat resurrection applies)."""
    for old_sid, popped in stale:
        try:
            _teardown_popped_session(popped, end_reason="superseded_by_resume")
        except Exception:
            logger.exception("superseded runtime teardown failed sid=%s", old_sid)


def _schedule_agent_build(sid: str, delay: float = 0.05) -> None:
    """Pre-warm a deferred session's agent off the response path (session.create + cold resume; _sess() also builds on demand)."""

    def _run():
        if (session := _sessions.get(sid)) is not None:
            _start_agent_build(sid, session)
            _maybe_notify_auto_prune(sid, session.get("profile_home"))
    timer = threading.Timer(delay, _run)
    timer.daemon = True
    timer.start()


def _load_resume_transcript(persistence, stored_id: str, *, model_history_only: bool = False) -> tuple[list, list, list]:
    """(raw_history, display_history, ancestor_prefix) for a cold resume. The full lineage is materialized
    only while it fits sessions.max_resume_messages (the transcript is REST-paginated), else the tip alone.
    Read through ``open_long_read``, so a large transcript never queues on the store's writer mutex; a write the
    caller committed on ``persistence`` beforehand is visible to it."""
    from persistence_assembly import open_long_read

    with open_long_read(persistence) as reader:
        return _read_resume_transcript(reader, stored_id, model_history_only=model_history_only)


def _read_resume_transcript(persistence, stored_id: str, *, model_history_only: bool) -> tuple[list, list, list]:
    from persistence.conversation.messages import ConversationRequest, ResumeTooLarge
    from storage_limits import resolved_max_resume_messages
    tip = ConversationRequest(repair_alternation=True, include_row_ids=True)
    if model_history_only:
        raw_history = [m.as_openai_message() for m in persistence.messages.read_conversation(stored_id, tip)]
        return raw_history, [], []
    prefix_fits = True
    try:
        persistence.messages.assert_resume_safe(stored_id, max_messages=resolved_max_resume_messages())
    except ResumeTooLarge as exc:
        prefix_fits = False
        logger.info("resume %s: compression lineage exceeds the resume limit (%s); hydrating the tip segment only",
                    stored_id, exc)
    except Exception:
        logger.debug("resume lineage guard failed; loading full lineage", exc_info=True)
    if prefix_fits:
        return _resume_with_prefix(persistence, stored_id)
    raw_history = [m.as_openai_message() for m in persistence.messages.read_conversation(stored_id, tip)]
    return raw_history, raw_history, []


def _schedule_resume_hydration(sid: str, stored_id: str, db, *, close_db: bool = False, persistence=None,
                               model_history_only: bool = False) -> None:
    """Load a cold resume's transcript off the JSON-RPC response path; releases ``persistence`` (the storage
    interface handle beside ``db``) when done."""

    def _run() -> None:
        session = _sessions.get(sid)
        try:
            if session is None:
                return
            _emit("session.resume_progress", sid, {"phase": "history", "status": "loading"})
            with contextlib.nullcontext(persistence) if persistence is not None else _persistence_for(db) as handle:
                # Read-only mount (#85303): hydration is a read; an ended row stays ended —
                # the first real turn (prompt.submit) reopens it. But a restart discarded the
                # busy-queue, so retire never-drained accept rows (#125577) before the read —
                # with #128508 the reopen (and its retire) no longer runs on this path.
                def read():
                    if handle is not None:
                        handle.sessions.retire_undrained_queue_rows(stored_id)
                    return _load_resume_transcript(handle, stored_id, model_history_only=model_history_only)
                raw_history, display_history, prefix = _resume_read_with_retry(read)
            # Display keeps the full transcript; the model-fed history uses the
            # same canonicalization as gateway resume and the send path.
            history = canonicalize_replay_history(raw_history)
            if _sessions.get(sid) is not session:
                return
            with session["history_lock"]:
                session.update(history=history, display_history_prefix=prefix, resume_hydrating=False)
                if not model_history_only:
                    session["resume_message_count"] = len(display_history)
            # Deferred resumes answered before the transcript existed; cache the derived todo snapshot now.
            todo_state = _todo_state_from_history(history)
            if todo_state is not None and session.get("todo_state") is None:
                session["todo_state"] = todo_state
            session["resume_history_ready"].set()
            _emit("session.resume_progress", sid,
                  {"message_count": session["resume_message_count"], "phase": "history", "status": "complete"})
            _maybe_schedule_auto_continue(sid, session, stored_id)
            _start_agent_build(sid, session)
        except (Exception, ConfigBackendUnavailable) as exc:  # health: allow BLE001 -- reported as the resume failure
            logger.debug("resume history hydration failed for %s", sid, exc_info=True)
            if _sessions.get(sid) is not session:
                return
            message = resume_failed_message(exc)
            session.update(resume_hydrating=False, resume_history_error=message, agent_error=message, agent_error_surface=None)
            session["resume_history_ready"].set()
            session["agent_ready"].set()
            _emit("session.resume_progress", sid, {"message": message, "phase": "history", "status": "failed"})
            _emit("error", sid, {"message": message})
            with _sessions_lock:
                discarded = _sessions.pop(sid, None) if _sessions.get(sid) is session else None
            if (lease := (discarded or {}).get("active_session_lease")) is not None:
                lease.release()
        finally:
            if close_db and hasattr(db, "close"):
                try:
                    db.close()
                except Exception:
                    logger.debug("failed to close resume db for %s", sid, exc_info=True)
            _release_persistence(persistence)
    threading.Thread(target=_run, daemon=True).start()


def _session_pending_kind(sid: str) -> str:
    """Method of the server→client request *sid* is blocked on ("" when none)."""
    from tui_gateway import server_requests
    return server_requests.pending_kind(sid)


def _session_live_status(sid: str, session: dict) -> str:
    if _session_pending_kind(sid):
        return "waiting"
    ready = session.get("agent_ready")
    # Unset + build never started = a lazy watch session idling, not one stuck mid-construction.
    if ready is not None and not ready.is_set() and session.get("agent_build_started"):
        return "starting"
    return "working" if session.get("running") else "idle"


def _session_live_title(session: dict, key: str) -> str:
    title = str(session.get("pending_title") or "").strip()
    if profile_home := session.get("profile_home"):
        state_db = Path(profile_home) / "state.db"
        if state_db.is_file():
            import sqlite3
            with contextlib.suppress(Exception):
                with contextlib.closing(sqlite3.connect(state_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
                    conn.execute("PRAGMA query_only=1")
                    row = conn.execute("SELECT title FROM sessions WHERE id = ?", (key,)).fetchone()
                    if row and row[0]:
                        return str(row[0]).strip() or title
            return title
    with contextlib.suppress(Exception), _session_db(session) as db, _persistence_for(db) as persistence:
        title = str(persistence.sessions.get_title(key) or title or "").strip() if persistence is not None else title
    return title


def _session_live_item(sid: str, session: dict, current_sid: str = "") -> dict:
    key = _session_lookup_key(session, fallback=sid)
    agent = session.get("agent")
    history = list(session.get("history") or [])
    status = _session_live_status(sid, session)
    inflight = _inflight_snapshot(session)
    queued = _queued_prompt_snapshot(session)
    preview = next((" ".join(text.split())[:160] for msg in reversed(history)
                    if (text := _content_display_text(msg.get("content", msg.get("text", ""))).strip())), "")
    if queued:
        preview = " ".join(str(queued.get("user") or preview).split())[:160]
    elif inflight:
        preview = " ".join(str(inflight.get("assistant") or inflight.get("user") or preview).split())[:160]
    now = time.time()
    return {
        "current": sid == current_sid, "id": sid,
        "last_active": float(session.get("last_active") or session.get("created_at") or now),
        "message_count": len(history),
        "model": str(getattr(agent, "model", "") or _resolve_model()), "preview": preview,
        "session_key": key, "started_at": float(session.get("created_at") or now), "status": status,
        "title": _session_live_title(session, key),
    }


def _session_lookup_key(session: dict, *, fallback: str = "") -> str:
    return str(getattr(session.get("agent"), "session_id", None) or session.get("session_key") or fallback or "")


def _find_live_session_by_key(session_key: str, profile_home=_ANY_PROFILE) -> tuple[str, dict] | None:
    # Timestamp-based stored ids can exist in several profiles' stores; a bare-id match would hand
    # profile B's resume profile A's runtime, so profile-aware callers match on (profile_home, key).
    # Profile-aware callers pass the home they resolved; the match must then be on (profile_home,
    # session_key). See #100029.
    for sid, session in list(_sessions.items()):
        if (not session.get("_finalized") and _session_lookup_key(session, fallback=sid) == session_key
                and _live_profile_matches(session, profile_home)):
            return sid, session
    return None


def _fallback_session_info(session: dict) -> dict:
    agent = session.get("agent")
    if agent is not None:
        return {**_session_info(agent), **_session_control_info(session)}
    # The SESSION's own workspace, not the launch dir (wrong project in the desktop Files pane). `branch` is
    # always emitted ("" outside git) so a stale label clears; `desktop_contract` missing reads as "out of date".
    # Reporting `_default_session_cwd()` here told a lazily-resumed session's client that its workspace was
    # wherever the gateway process happened to start, so the desktop Files pane painted the wrong project
    # even after the renderer rebound correctly (#71254). `branch` is always emitted ("" outside a git repo)
    # so a client can clear a stale label instead of retaining it — the same contract `_lazy_session_info`
    # above already follows.
    cwd = _session_cwd(session)
    return {
        "cwd": cwd, "branch": git_probe.branch(cwd), "project": _session_project_info(session, cwd), "lazy": True,
        **_lazy_info_route(session, {}), "skills": {}, "tools": {}, "desktop_contract": DESKTOP_BACKEND_CONTRACT,
        **_session_control_info(session),
    }


def _history_row_id(msg: dict) -> int | None:
    row_id = msg.get("_row_id")
    return row_id if isinstance(row_id, int) and not isinstance(row_id, bool) else None


def _durable_ids(msg) -> set:
    """A row's durable identities: its ``message_uid`` (and the uids a merged turn absorbed), else ``_row_id``."""
    if not isinstance(msg, dict):
        return set()
    from agent.message_metadata import ABSORBED_MESSAGE_UIDS, MESSAGE_UID
    ids = {("uid", uid) for uid in [msg.get(MESSAGE_UID), *(msg.get(ABSORBED_MESSAGE_UIDS) or ())] if isinstance(uid, str) and uid}
    row_id = _history_row_id(msg)
    return ids | ({("row", row_id)} if row_id is not None else set())


def _legacy_display_anchor(display: list[dict], memory: list[dict]) -> int:
    """Align an identity-free model prefix without consuming later repeated turns."""
    prefix = [(msg.get('role'), _coerce_message_text(msg.get('content'))) for msg in display]
    cursor = 0
    for index, msg in enumerate(memory):
        if not isinstance(msg, dict):
            continue
        value = (msg.get('role'), _coerce_message_text(msg.get('content')))
        if value not in prefix[cursor:]:
            continue  # live-only row (persist override, injected note): never exhausts the display prefix
        cursor = prefix.index(value, cursor) + 1  # verification candidates may be absent from the model projection
        if cursor == len(prefix):
            return index
    return -1


def _carried_text_key(msg: dict) -> tuple | None:
    """A rotated copy can have a new physical row id. An edit can keep the same UID."""
    from session_rules.turns import STEER_DISPLAY_KIND, message_uid_or_none
    if not isinstance(msg, dict) or msg.get("role") not in ("user", "assistant"):
        return None
    uid = message_uid_or_none(msg)
    if (not uid or not isinstance(msg.get("content"), str) or msg.get("tool_calls")
            or msg.get("_compressed_summary") or msg.get("display_kind") == STEER_DISPLAY_KIND):
        return None
    return uid, msg["role"], msg.get("timestamp"), msg.get("display_kind"), msg["content"]


def _carried_text_anchor(display: list[dict], memory: list[dict], displayed: set[tuple]) -> int:
    """An in-place carry can be the newest insert even though progress follows it on screen."""
    newest = 0
    for row in display:
        row_id = _history_row_id(row)
        if row_id is None:
            return -1  # Without a complete physical boundary the DB could be ahead.
        newest = max(newest, row_id)
    # New writers show the carried row itself; older split histories show its earlier original.
    return max((i for i, msg in enumerate(memory) if isinstance(msg, dict)
                and (_history_row_id(msg) or 0) >= newest and _carried_text_key(msg) in displayed), default=-1)


def _reconcile_display_with_live(db_display: list[dict], in_memory: list[dict]) -> list[dict]:
    """Merge the persisted DISPLAY lineage with the in-memory live history: ``db_display`` is verbatim and
    candidate-inclusive (verification rows the model history collapses out) but can lag by a flush;
    ``in_memory`` is the recency authority but the collapsed *model* projection. Keep the DB display as base,
    append only the in-memory tail past the live copy of the last DB row — the verification answer survives a
    warm switch AND a not-yet-flushed live turn is kept. The anchor is the row's durable identity: matching on
    ``(role, text)`` picked the LAST equal text, so a repeated message ("ok" again) hid the unflushed turn.
    Identity-free projections align their ordered prefix; conflicting durable IDs never match by text."""
    if not db_display:
        return in_memory
    if not in_memory:
        return db_display

    anchor_ids = _durable_ids(db_display[-1])
    last_shared = max((idx for idx, msg in enumerate(in_memory) if _durable_ids(msg) & anchor_ids), default=-1)
    if last_shared == -1 and (not anchor_ids or not any(_durable_ids(msg) for msg in in_memory)):
        last_shared = _legacy_display_anchor(db_display, in_memory)
    if last_shared == len(in_memory) - 1:
        return db_display
    # Compaction can leave the prompt after the anchor in model order but before it in display order.
    # Only skip exact carried copies, never a new send of the same text or a turn without an identity.
    displayed = {key for msg in db_display if (key := _carried_text_key(msg)) is not None}
    if last_shared == -1:
        last_shared = _carried_text_anchor(db_display, in_memory, displayed)
        if last_shared == -1:
            return db_display  # DB ahead or diverged
    tail = in_memory[last_shared + 1 :]
    return db_display + [msg for msg in tail if _carried_text_key(msg) not in displayed]


_LIVE_DISPLAY_COUNT_CACHE: dict[tuple[str, tuple, str], tuple[int | None, bool]] = {}
_LIVE_DISPLAY_COUNT_LOCK = threading.Lock()
_LIVE_DISPLAY_COUNT_MAX_ENTRIES = 256
_LIVE_PAGE_MAX_BACKFILLS = 8


def _decode_row_json(value):
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError:
        return value


def _transcript_row_to_history_dict(row) -> dict:
    """Convert a ``TranscriptRow`` into the OpenAI-style history dict ``_history_to_messages`` and
    ``_reconcile_display_with_live`` expect, preserving ``_row_id`` and decoded tool/sidecar payloads."""
    from session_rules.turns import sanitize_context

    content = row.content
    if row.role in {"user", "assistant"} and isinstance(content, str):
        content = sanitize_context(content).strip()
    msg: dict = {
        "role": row.role,
        "content": content,
        "_db_persisted": True,
        "_row_id": int(row.id),
    }
    if row.timestamp is not None:
        msg["timestamp"] = row.timestamp
    if row.message_uid:
        msg["message_uid"] = row.message_uid
    if row.absorbed_message_uids:
        absorbed = _decode_row_json(row.absorbed_message_uids)
        if isinstance(absorbed, list):
            msg["_absorbed_message_uids"] = absorbed
    if row.tool_calls:
        decoded_calls = _decode_row_json(row.tool_calls)
        if isinstance(decoded_calls, list):
            msg["tool_calls"] = decoded_calls
    for key, value in (
        ("api_content", row.api_content),
        ("display_kind", row.display_kind),
        ("display_metadata", row.display_metadata),
        ("tool_call_id", row.tool_call_id),
        ("tool_name", row.tool_name),
        ("effect_disposition", row.effect_disposition),
        ("message_id", row.platform_message_id),
        ("finish_reason", row.finish_reason),
        ("reasoning", row.reasoning),
    ):
        if value:
            msg[key] = value
    if row.compressed_summary:
        msg["_compressed_summary"] = True
    if row.observed:
        msg["observed"] = True
    if row.reasoning_content is not None:
        msg["reasoning_content"] = row.reasoning_content
    for key, value in (
        ("reasoning_details", row.reasoning_details),
        ("codex_reasoning_items", row.codex_reasoning_items),
        ("codex_message_items", row.codex_message_items),
    ):
        if value is not None:
            msg[key] = _decode_row_json(value)
    return msg


def _sqlite_visible_wire_count(resolved_path: Path, chain: list[str]) -> int | None:
    """Count visible wire messages across *chain* directly in SQLite without deserializing JSON blobs."""
    if not chain or not resolved_path.is_file():
        return None
    try:
        from hermes_cli.sqlite_safe_read import connect_tracked
        from persistence.sqlite.conversation._store.messages_sql import DISPLAY_VISIBLE_SQL
        from sqlite_support import read_only_db_uri

        with contextlib.closing(connect_tracked(read_only_db_uri(resolved_path), uri=True, timeout=0.5)) as conn:
            conn.execute("PRAGMA query_only=1")
            cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)").fetchall()}
            if not cols or "session_id" not in cols or "role" not in cols or "content" not in cols:
                return None
            marks = ",".join("?" for _ in chain)
            clauses = [f"session_id IN ({marks})"]
            if "active" in cols and "compacted" in cols:
                clauses.append("(active = 1 OR compacted = 1)")
            elif "active" in cols:
                clauses.append("active = 1")
            clauses.append("role IN ('user', 'assistant', 'tool', 'system')")
            if "display_metadata" in cols:
                clauses.append(DISPLAY_VISIBLE_SQL.lstrip().removeprefix("AND ").strip())
            if "display_kind" in cols:
                clauses.append("COALESCE(display_kind, '') != 'hidden'")
            clauses.append("NOT (role = 'user' AND ltrim(COALESCE(content, '')) LIKE '[System:%')")
            detail_checks = []
            for text_col in ("reasoning", "reasoning_content"):
                if text_col in cols:
                    detail_checks.append(f"COALESCE({text_col}, '') != ''")
            for json_col in ("reasoning_details", "codex_reasoning_items", "codex_message_items"):
                if json_col in cols:
                    detail_checks.append(f"{json_col} IS NOT NULL")
            if detail_checks:
                assistant_detail = f"(role = 'assistant' AND ({' OR '.join(detail_checks)}))"
                clauses.append(f"(role = 'tool' OR trim(COALESCE(content, '')) != '' OR {assistant_detail})")
            else:
                clauses.append("(role = 'tool' OR trim(COALESCE(content, '')) != '')")
            if len(chain) == 1 and "display_order" in cols:
                group_expr = "COALESCE(display_order, id)"
            elif "display_identity" in cols:
                group_expr = "COALESCE(display_identity, CAST(id AS TEXT))"
            else:
                group_expr = "id"
            sql = f"SELECT COUNT(*) FROM (SELECT DISTINCT {group_expr} FROM messages WHERE {' AND '.join(clauses)})"
            row = conn.execute(sql, tuple(chain)).fetchone()
            return int(row[0]) if row is not None else 0
    except Exception:
        logger.debug("fast SQLite visible count failed; falling back to display_count", exc_info=True)
        return None


def _cached_lineage_display_count(persistence, db, key: str) -> tuple[int | None, bool]:
    """Fast SQLite visible message count across a session lineage, cached by ``sqlite_data_version_token``.

    Returns ``(count, is_wire_exact)`` where ``is_wire_exact`` is True when empty/hidden rows were
    already excluded across the full lineage in SQLite.
    """
    db_path = getattr(db, "db_path", None)
    if db_path is None:
        scope = getattr(persistence, "scope", None)
        if getattr(scope, "profile_dir", None) is not None:
            db_path = Path(scope.profile_dir) / "state.db"
    resolved = None
    cache_key = None
    if db_path is not None:
        try:
            from hermes_cli.sqlite_safe_read import sqlite_data_version_token
            resolved = Path(db_path).resolve()
            dv_token = sqlite_data_version_token(resolved)
            if dv_token is not None:
                cache_key = (str(resolved), dv_token, key)
                with _LIVE_DISPLAY_COUNT_LOCK:
                    cached = _LIVE_DISPLAY_COUNT_CACHE.get(cache_key)
                    if cached is not None:
                        return cached
        except Exception:
            cache_key = None
    chain: list[str] = [key]
    lineage_repo = getattr(persistence, "lineage", None)
    if lineage_repo is not None and callable(getattr(lineage_repo, "lineage", None)):
        with contextlib.suppress(Exception):
            resolved_chain = lineage_repo.lineage(key)
            if resolved_chain:
                chain = list(resolved_chain)
    result: tuple[int | None, bool] = (None, False)
    if resolved is not None:
        exact_count = _sqlite_visible_wire_count(resolved, chain)
        if exact_count is not None:
            result = (exact_count, True)
    if result[0] is None:
        display_count = getattr(persistence.messages, "display_count", None)
        if callable(display_count):
            result = (sum(int(display_count(seg)) for seg in chain), False)
    if cache_key is not None and result[0] is not None:
        with _LIVE_DISPLAY_COUNT_LOCK:
            if len(_LIVE_DISPLAY_COUNT_CACHE) >= _LIVE_DISPLAY_COUNT_MAX_ENTRIES:
                _LIVE_DISPLAY_COUNT_CACHE.pop(next(iter(_LIVE_DISPLAY_COUNT_CACHE)))
            _LIVE_DISPLAY_COUNT_CACHE[cache_key] = result
    return result


def _live_visible_history(session: dict, db, in_memory_fallback: list[dict]) -> list[dict]:
    """User-visible DISPLAY projection for a live/warm session: the persisted display lineage (same read as
    resume/REST so the payloads agree) reconciled with the in-memory tail; in-memory when the DB is unavailable."""
    from persistence.conversation.messages import ConversationRequest, TranscriptView
    key = session.get("session_key")
    with _persistence_for(db) as persistence:
        if persistence is not None and key:
            try:
                # The DISPLAY view: a compacted session's archived turns are still the user's
                # conversation; without them a warm switch repainted the chat as summary + tail only.
                display = [m.as_openai_message() for m in persistence.messages.read_conversation(
                    key, ConversationRequest(view=TranscriptView.DISPLAY, include_lineage=True, include_row_ids=True))]
                # See #92080.
                return _reconcile_display_with_live(display, in_memory_fallback)
            except Exception:
                logger.debug("live display projection read failed", exc_info=True)
    return in_memory_fallback


def _live_paged_messages(
    session: dict,
    db,
    in_memory_fallback: list[dict],
    *,
    message_limit: int,
    inline_images: bool,
) -> tuple[list[dict], int, bool] | None:
    """Bounded latest-page DISPLAY read for ``_live_session_payload`` when ``message_limit`` is set.

    Reads only the tail via ``read_transcript_page(view=DISPLAY, include_lineage=True, latest=True)``,
    reconciles unflushed live turns, backfills hidden rows so the visible page matches full-scan semantics,
    and obtains full visible ``message_count`` via SQLite ``display_count`` (without deserializing the full
    transcript). Returns ``None`` when the backing store lacks ``read_transcript_page`` (caller falls back).
    """
    from persistence.conversation.messages import TranscriptRead, TranscriptView
    key = session.get("session_key")
    profile_home = session.get("profile_home")
    with _persistence_for(db) as persistence:
        if persistence is None or not key:
            return None
        read_page = getattr(persistence.messages, "read_transcript_page", None)
        if not callable(read_page):
            return None
        try:
            initial_limit = min(max(message_limit + 24, message_limit + (message_limit // 4), 32), 500)
            page = read_page(
                key,
                TranscriptRead(
                    view=TranscriptView.DISPLAY,
                    include_lineage=True,
                    latest=True,
                    limit=initial_limit,
                ),
            )
            db_rows = [_transcript_row_to_history_dict(row) for row in page.rows]
            reconciled = _reconcile_display_with_live(db_rows, in_memory_fallback)
            live_tail = reconciled[len(db_rows):]
            projected = _history_to_messages(reconciled, profile_home=profile_home, image_urls=inline_images)

            # Backfill older DB pages when hidden/marker/carrier rows leave us short of
            # `message_limit + 1` (needed both to fill the page and prove `has_more` accurately).
            backfills = 0
            while (
                len(projected) <= message_limit
                and page.has_more
                and page.next_cursor is not None
                and backfills < _LIVE_PAGE_MAX_BACKFILLS
            ):
                older = read_page(
                    key,
                    TranscriptRead(
                        view=TranscriptView.DISPLAY,
                        include_lineage=True,
                        latest=True,
                        limit=min(max(message_limit, 32), 500),
                        before_cursor=page.next_cursor,
                    ),
                )
                if not older.rows:
                    page = older
                    break
                older_dicts = [_transcript_row_to_history_dict(row) for row in older.rows]
                db_rows = older_dicts + db_rows
                reconciled = db_rows + live_tail
                projected = _history_to_messages(reconciled, profile_home=profile_home, image_urls=inline_images)
                page = older
                backfills += 1

            has_more = len(projected) > message_limit or bool(page.has_more)
            messages = projected[-message_limit:] if len(projected) > message_limit else projected
            if not page.has_more:
                total_count = len(projected)
            else:
                live_tail_visible = (
                    len(_history_to_messages(live_tail, profile_home=profile_home, image_urls=inline_images))
                    if live_tail
                    else 0
                )
                db_visible_in_window = len(projected) - live_tail_visible
                hidden_in_window = max(0, len(db_rows) - db_visible_in_window)
                db_total, wire_exact = _cached_lineage_display_count(persistence, db, key)
                if db_total is not None and wire_exact:
                    total_count = max(len(projected), db_total + live_tail_visible)
                elif db_total is not None and db_total >= len(db_rows):
                    total_count = max(len(projected), db_total - hidden_in_window + live_tail_visible)
                else:
                    total_count = max(
                        len(projected),
                        int(session.get("resume_message_count") or 0),
                        len(in_memory_fallback),
                    )
            return messages, total_count, has_more
        except Exception:
            logger.debug("live paged display projection read failed; falling back", exc_info=True)
            return None


def _live_session_payload(
    sid: str, session: dict, *, cols: int | None = None, touch: bool = False,
    transport: Transport | None = None, omit_messages: bool = False, inline_images: bool = True,
    include_info: bool = True, message_limit: int | None = None) -> dict:
    with session["history_lock"]:
        if cols is not None:
            session["cols"] = cols
        if transport is not None:
            _rebind_live_transport(sid, session, transport)
        if touch:
            # #84417: do not re-fire the live turn's original user text from a stale server-queue
            # self-duplicate after settle.
            session["last_active"] = time.time()
        in_memory_history = list(session.get("display_history_prefix") or []) + list(session.get("history") or [])
        inflight, queued = _inflight_snapshot(session), _queued_prompt_snapshot(session)
        running, turn_started_at = bool(session.get("running")), _turn_started_at(session)
    # Persisted display lineage via the session's profile-aware DB (not the launch ``_get_db()``), read
    # outside the history lock (the DB has its own). ``omit_messages`` skips the read (fast path);
    # a bounded ``message_limit`` pages the latest display rows instead of projecting the whole lineage.
    if omit_messages:
        messages = []
        total_count = len(in_memory_history)
        has_more = False
    else:
        paged = None
        if message_limit is not None and message_limit > 0:
            with _session_db(session) as db:
                paged = _live_paged_messages(
                    session, db, in_memory_history,
                    message_limit=message_limit, inline_images=inline_images,
                )
        if paged is not None:
            messages, total_count, has_more = paged
        else:
            with _session_db(session) as db:
                history = _live_visible_history(session, db, in_memory_history)
            all_messages = _history_to_messages(
                history, profile_home=session.get("profile_home"), image_urls=inline_images)
            total_count = len(all_messages)
            has_more = message_limit is not None and len(all_messages) > message_limit
            messages = all_messages[-message_limit:] if has_more else all_messages
    payload = {
        "info": _fallback_session_info(session) if include_info else {},
        "message_count": total_count,
        "messages": messages,
        "messages_omitted": omit_messages, "running": running, "turn_started_at": turn_started_at,
        "session_id": sid, "session_key": _session_lookup_key(session, fallback=sid),
        "started_at": float(session.get("created_at") or time.time()),
        "status": _session_live_status(sid, session),
    }
    for key, value in (("inflight", inflight), ("queued", queued),
                       ("pending_approval", _pending_approval_request_payload(str(session.get("session_key") or ""))),
                       ("open_requests", _open_requests(sid)),
                       ("pending_connection", _pending_connection_request_payload(sid))):
        if value:
            payload[key] = value
    if has_more:
        payload["has_more"] = True
    return _attach_todo_state(payload, session)


def _main_runtime_from_agent(agent) -> dict | None:
    """Aux-client main_runtime override from a live agent, so a one-shot inherits the session's runtime."""
    if agent is None:
        return None
    runtime: dict = {}
    # ``session_id`` rides along so a session-bound ``llm.oneshot`` (title, approval) on an OpenCode
    # route sends the conversation's ``x-opencode-session`` like the main turn does (#112717).
    for field in ("provider", "model", "base_url", "api_key", "api_mode", "auth_mode", "session_id"):
        value = getattr(agent, field, None)
        if isinstance(value, str) and value.strip():
            runtime[field] = value.strip()
        elif field == "api_key" and callable(value):
            runtime[field] = value
    return runtime or None


def register(server):
    bind_module(globals(), server)
