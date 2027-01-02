"""Persistent dashboard compute-host child: owns live AIAgent objects when
``dashboard.turn_isolation`` is enabled; frames are line-JSON over stdin/stdout."""

from __future__ import annotations

# First, like every entry point: stdio, import-path and environ-lifetime fixes (hermes_bootstrap).
# Only as ``python -m``: tests import this module, and the bootstrap's TMPDIR/scratch exports
# must not fire in a library importer.
if __name__ == "__main__":
    import hermes_bootstrap

import argparse
import concurrent.futures
import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Collection

from agent.deadline import poll_until
from gateway.gc_tuning import pause_boot_gc, tune_child_gc
from hermes_cli.config_backend import ConfigBackendUnavailable
from hermes_cli.route_metrics import GC_PAUSES
from tui_gateway.cards_capability import CLIENT_DRAWS_CARDS
from tui_gateway.host_supervisor import MUTATOR_ROUTE_TABLE, _build_sha

# By name: ``python -m`` makes ``__name__`` "__main__", which perf_telemetry does not read signals from.
logger = logging.getLogger("tui_gateway.compute_host")


def now_ns() -> int:
    return time.perf_counter_ns()


class _HostTransport:
    def __init__(self, emit: Callable[[dict[str, Any]], None]) -> None:
        self._emit = emit

    def write(self, obj: dict) -> bool:
        sid = ""
        with contextlib.suppress(Exception):
            if obj.get("method") == "event":
                sid = str(((obj.get("params") or {}).get("session_id")) or "")
        self._emit({"type": "rpc", "sid": sid, "message": obj})
        return True

    def close(self) -> None:
        return None


# Slice of ``ComputeHost.shutdown``'s budget held back for the post-drain finalize: the
# supervisor SIGKILLs the host 10s (= default ``wait``) after SIGTERM, so a drain that ate
# the whole budget would leave the flush racing that kill and persist nothing.
_FLUSH_RESERVE_SECS = 1.0

# Fallback control.error text when a routed server method returns an error without a message.
_CONTROL_FAILURES = {
    "session.save": "session save failed", "session.compress": "session compression failed"}


def _live_mcp_session() -> bool:
    """Check actual clients, excluding lazy registrations and other profiles."""
    from tools.mcp.models import _key_scope, current_registry_scope, get_runtime_store
    scope = current_registry_scope()
    store = get_runtime_store()
    with store.lock:
        return any(client.session is not None and (
            store.scope_keys.get(key, _key_scope(key)) == scope or scope in store.tool_scopes.get(key, ()))
            for key, client in store.servers.items())


def _host_open_work(server, sid: str, session: dict) -> bool:
    from approval.gate import get_pending_gateway_approval
    from tui_gateway import notification_park
    from hermes_cli import heartbeat, loops
    from hermes_cli.goals.manager import _get_session_db
    from agent.completion_notices.awaiting import awaits_notification
    from terminal_backends.process_registry import process_registry

    key = session["session_key"]
    agent = session["agent"]
    owners = server._session_process_owners(session)
    warmer = getattr(agent, "_prompt_cache_warmer", None)
    def scheduled():
        db = _get_session_db()
        if db is None:
            return True
        for prefix, model in (("loop:", loops.LoopState), ("heartbeat:", heartbeat.HeartbeatState)):
            raw = db.state_meta.get(prefix + key)
            if raw is not None and model.from_json(raw).status == "active":
                return True
        return False

    # A stopped turn still owns its queued process completions. The ordinary
    # disconnected-tab reaper intentionally relaxes that rule after Stop.
    return bool(
        server._session_pending_kind(sid) or get_pending_gateway_approval(key)
        or getattr(agent, "_active_children", None)
        or server._session_has_active_delegations(sid, session)
        or server._visible_subagent_records(sid, session.get("transport"), session)
        or (warmer is not None and warmer.status["state"] != "inactive")
        or scheduled()
        or _live_mcp_session()
        or awaits_notification(process_registry, owners)
        # The notice check refreshed detached processes. close() also kills
        # jobs that never requested notifications, including earlier owners'.
        or any(process_registry.running_owned_by(owner) for owner in owners)
        or any(server._session_owns_notification_event(sid, session, event) for event in notification_park.parked()))


def _idle_candidate(session, cutoff):
    return (session.get("agent") is not None and session.get("last_active", float("inf")) <= cutoff
            and not any(session.get(key) for key in (
                "running", "_finalized", "_closing", "inflight_turn", "_notif_turn_claim", "_notif_parked_holds",
                "_kanban_pending", "_between_turns_compaction", "pending_model_switch", "queued_prompts"))
            and not (session.get("_run_thread") and session["_run_thread"].is_alive())
            and not (session.get("_compute_host_control_tail") and not session["_compute_host_control_tail"].done()))


class ComputeHost:
    # frame ``type`` -> handler method name (resolved per call so monkeypatches take effect).
    _FRAME_HANDLERS: dict[str, str] = {
        "turn.start": "_handle_turn_start", "interrupt": "_handle_interrupt",
        "respond": "_handle_respond", "reload_mcp": "_handle_reload_mcp",
        "control": "_handle_control", "shutdown": "_handle_shutdown"}

    def __init__(
        self, *, stdout: Any = None, max_workers: int | None = None,
        heartbeat_secs: float | None = None) -> None:
        self._stdout = stdout or sys.stdout
        self._write_lock = threading.Lock()
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_workers or _default_workers(), thread_name_prefix="compute-host-turn")
        # A commit-winning idle compaction can hold history_lock. Never join it
        # on stdin, nor queue Stop behind the (possibly saturated) turn pool.
        self._control_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="compute-host-compaction-control")
        self._closed = threading.Event()
        self._parent_pid = os.getppid()
        self._boot_id = uuid.uuid4().hex
        self._progress_counter = 0
        self._eviction_pass = None
        self._progress_lock = threading.Lock()
        # Future -> the ``sid`` whose turn it runs; ``shutdown`` leaves live sids unfinalized.
        self._turn_futures: dict[concurrent.futures.Future, str] = {}
        self._turn_futures_lock = threading.Lock()
        self._transport = _HostTransport(self.emit)
        self._heartbeat_secs = (
            float(heartbeat_secs) if heartbeat_secs is not None
            else float(os.environ.get("HERMES_COMPUTE_HOST_HEARTBEAT_SECS") or "15"))
        if self._heartbeat_secs > 0:
            for target, name in (
                (self._heartbeat_loop, "compute-host-heartbeat"),
                (self._parent_guard_loop, "compute-host-ppid-guard")):
                threading.Thread(target=target, name=name, daemon=True).start()

    def emit(self, frame: dict[str, Any]) -> None:
        frame.setdefault("host_ns", now_ns())
        data = json.dumps(frame, separators=(",", ":"), ensure_ascii=False)
        with self._write_lock:
            print(data, file=self._stdout, flush=True)

    def _reply(self, kind: str, sid: str, request_id: Any, **extra: Any) -> None:
        """Emit a per-session frame keyed by the request it answers."""
        self.emit({"type": kind, "sid": sid, "request_id": request_id, **extra})

    def close(self) -> None:
        self._closed.set()
        self._executor.shutdown(wait=False, cancel_futures=True)
        self._control_executor.shutdown(wait=False, cancel_futures=True)
        # Every caller exits next: a foreground command still running in its own process group
        # would outlive the host. The hard kill (no TERM grace, 0.5 s budget) keeps a
        # SIGTERM-ignoring command from spending the flush reserve below.
        with contextlib.suppress(Exception):
            from terminal_backends.environment_foreground import kill_live_foreground_processes
            kill_live_foreground_processes(now=True)
        # ...and the opt-in shared-metrics rows that atexit hook would have written (bounded).
        from hermes_cli.observability.shared_metrics_process import flush_before_hard_exit
        flush_before_hard_exit()

    def shutdown(self, *, reason: str = "shutdown", wait: float = 10.0) -> None:
        """Drain in-flight turns, then finalize every session.

        ``_finalize_session`` is a one-shot latch, so finalizing before the drain would spend
        it mid-turn and release the lease. ``_FLUSH_RESERVE_SECS`` (at most half of ``wait``)
        is withheld from the drain so the flush still runs when turns outlast the window.
        Sessions still running at the deadline are skipped (unfinalized keeps them
        recoverable; atexit ``server._shutdown_sessions`` may re-finalize them).
        """
        self._closed.set()
        budget = max(0.0, wait)
        poll_until(lambda: not self._live_turns(), budget - min(_FLUSH_RESERVE_SECS, budget / 2.0), 0.05)
        with self._turn_futures_lock:
            live_sids = {sid for f, sid in self._turn_futures.items() if sid and not f.done()}
        self.flush_all_sessions(reason=reason, skip_sids=live_sids)
        self.close()

    def flush_all_sessions(
        self, *, reason: str = "shutdown", skip_sids: Collection[str] | None = None) -> None:
        """Finalize every server session except ``skip_sids`` (turn still live)."""
        try:
            from tui_gateway import server
        except Exception:
            return
        skip = set(skip_sids or ())
        for sid, session in list(server._sessions.items()):
            if sid in skip:
                continue
            with contextlib.suppress(Exception):
                server._finalize_session(session, end_reason=f"compute_host_{reason}")

    def handle_frame(self, frame: dict[str, Any]) -> None:
        kind = str(frame.get("type") or "")
        handler = self._FRAME_HANDLERS.get(kind)
        if handler is None:
            self.emit({
                "type": "error", "request_id": frame.get("request_id"),
                "message": f"unknown frame type: {kind}"})
        else:
            if kind in {"interrupt", "turn.start", "control", "reload_mcp"}:
                from tui_gateway import server
                session = server._sessions.get(str(frame.get("sid") or ""))
                tail = (session or {}).get("_compute_host_control_tail")
                if session is not None and (
                    (tail is not None and not tail.done())
                    or (kind == "interrupt" and (
                        session.get("_between_turns_compaction") is not None
                        or getattr(session.get("agent"), "compression_between_turns", False) is True))
                ):
                    # One FIFO worker preserves Stop -> next prompt/control order.
                    # Respond frames bypass this queue so other sessions' questions
                    # remain answerable while the commit winner finishes.
                    session["_compute_host_control_tail"] = self._control_executor.submit(
                        getattr(self, handler), dict(frame))
                    return
            getattr(self, handler)(frame)

    def _handle_shutdown(self, frame: dict[str, Any]) -> None:
        self.emit({"type": "shutdown.ack", "request_id": frame.get("request_id")})
        # Explicit shutdown is a clean close; SIGTERM and orphan paths do the durability flush.
        self.close()

    def _track_turn_future(self, future: concurrent.futures.Future, sid: str) -> None:
        """Track an in-flight turn; the done callback pops it or the map grows forever."""
        with self._turn_futures_lock:
            self._turn_futures[future] = sid
        future.add_done_callback(self._untrack_turn_future)

    def _untrack_turn_future(self, future: concurrent.futures.Future) -> None:
        with self._turn_futures_lock:
            self._turn_futures.pop(future, None)

    def _handle_turn_start(self, frame: dict[str, Any]) -> None:
        future = self._executor.submit(self._run_real_turn, dict(frame))
        self._track_turn_future(future, str(frame.get("sid") or ""))

    def _guarded(
        self, frame: dict[str, Any], error_kind: str, body: Callable, *,
        on_error: Callable[[str], None] | None = None, **error_extra: Any) -> None:
        """Run ``body(server, sid, request_id)``; any exception becomes an ``error_kind`` reply."""
        sid = str(frame.get("sid") or "")
        request_id = frame.get("request_id")
        try:
            from tui_gateway import server
            if error_kind == "control.error" and (session := server._sessions.get(sid)):
                self._touch_session(session)
            body(server, sid, request_id)
        except (Exception, ConfigBackendUnavailable) as exc:  # health: allow BLE001 -- the frame's one reply (the outage is a SystemExit)
            if on_error is not None:
                on_error(sid)
            self._reply(error_kind, sid, request_id, **error_extra, message=str(exc))

    def _handle_interrupt(self, frame: dict[str, Any]) -> None:
        def body(server: Any, sid: str, request_id: Any) -> None:
            session = server._sessions.get(sid)
            if session is None:
                self._reply("interrupt.ack", sid, request_id, applied=False)
                return
            # In the child the shared helper interrupts the local agent and releases this
            # process's pending clarify Event (the parent only has a metadata mirror).
            server._interrupt_session_turn(sid, session)
            self._reply("interrupt.ack", sid, request_id, applied=True, applied_ns=now_ns())
        self._guarded(frame, "interrupt.ack", body, applied=False)

    def _handle_respond(self, frame: dict[str, Any]) -> None:
        """Resolve a server→client request this host owns: ``params.frame`` is the client's JSON-RPC response
        frame relayed by the parent; ``params.lock`` is one batch-clarify lock (answered with ``clarify.lock``'s
        result so the parent can ack the client); ``params.cancel`` withdraws this session's open requests of
        one ``method`` (the parent's own cancel never reaches a wait owned here)."""
        def body(server: Any, sid: str, request_id: Any) -> None:
            params = frame.get("params")
            error = ("session not found" if sid not in server._sessions
                     else None if isinstance(params, dict) else "response params must be an object")
            if error:
                self._reply("respond.error", sid, request_id, message=error)
                return
            from tui_gateway import server_requests
            if isinstance(params, dict) and isinstance(params.get("human_input"), dict):
                from tui_gateway.methods_human_input import child_call
                try:
                    result = child_call(server, sid, params["human_input"])
                    response = {"jsonrpc": "2.0", "id": request_id, "result": result}
                except (ValueError, TypeError, KeyError, PermissionError, RuntimeError) as exc:
                    logging.getLogger(__name__).info(
                        "Human input child rejected exception_class=%s", type(exc).__name__)
                    self._reply("respond.error", sid, request_id, message="Human input unavailable")
                    return
            elif isinstance(params.get("lock"), dict):
                response = server._methods["clarify.lock"](request_id, params["lock"])
            elif isinstance(cancel := params.get("cancel"), dict):
                withdrawn = server_requests.cancel(sid, str(cancel.get("reason") or "resolved"), method=str(cancel["method"]))
                response = {"jsonrpc": "2.0", "id": request_id, "result": {"cancelled": withdrawn}}
            elif isinstance(dismiss := params.get("dismiss_optional_cards"), dict):
                from approval.schedule_card import dismiss_optional_cards
                session_rec = server._sessions.get(sid) or {}
                target_key = str(dismiss.get("session_key") or session_rec.get("session_key") or "")
                withdrawn = dismiss_optional_cards(target_key) if target_key else 0
                response = {"jsonrpc": "2.0", "id": request_id, "result": {"dismissed": withdrawn}}
            else:
                response_frame = params.get("frame") if isinstance(params.get("frame"), dict) else params
                resolved = server_requests.resolve_response(response_frame, self._transport)
                response = {"jsonrpc": "2.0", "id": request_id, "result": {"status": "ok" if resolved else "expired"}}
            self._reply("respond.ack", sid, request_id, response=response)
        self._guarded(frame, "respond.error", body)

    def _run_real_turn(self, frame: dict[str, Any]) -> None:
        sid = str(frame.get("sid") or "")
        request_id = str(frame.get("request_id") or uuid.uuid4().hex)
        if not sid:
            self._reply("turn.error", sid, request_id, message="sid required")
            return
        try:
            from tui_gateway import server
            session = self._ensure_server_session(server, frame)
            session["_legacy_mobile_client"] = bool(frame.get("legacy_mobile"))
            if (notify_cb := session.get("_gateway_notify_cb")) is not None:
                notify_cb.individual_schedule_cards = session["_legacy_mobile_client"]
            # #101416: the parent already holds this session's active-session lease (claimed in
            # prompt.submit before routing here). Install the inert borrow BEFORE the turn runs, or
            # _admit_prompt_turn re-claims from this child pid and is fenced out by the parent's own
            # registry entry ("already has a live owner"). Unknown flag (parent predates the field):
            # no borrow, legacy self-claim path, unchanged behaviour.
            server._install_borrowed_lease(sid, session, frame)
            text = frame["text"] if "text" in frame else frame.get("prompt", "")
            inflight = frame["text"] if "text" in frame else frame.get("prompt")
            with session["history_lock"]:
                queued_gen = frame.get("queued_prompt_generation")
                current_gen = int(session.get("_queued_prompt_generation", 0))
                if queued_gen is not None and current_gen != int(queued_gen):
                    self._reply("turn.end", sid, request_id, interrupted=True,
                                dispatch_refused=True, ended_ns=now_ns())
                    return
                if session.get("running"):
                    self._reply("turn.error", sid, request_id, message="session busy")
                    return
                _adopt_history_cut(session, frame)
                session.update(running=True, _turn_cancel_requested=False, last_active=time.time())
                session.pop("_notif_turn_claim", None)
                server._start_inflight_turn(session, inflight)
                turn_started_at = time.time()
            self._reply("turn.started", sid, request_id, started_ns=now_ns())
            with contextlib.suppress(Exception):
                server._ensure_session_db_row(session)
                # #85303: the parent's prompt.submit reopened this row before dispatching here (or
                # the turn would not have been admitted), but an old parent predating that fix --
                # or a synthesized re-entry -- must not strand the child's transcript writes in a
                # row still marked ended_at. Same best-effort shape as the row binding above.
                with server._session_db(session) as db:
                    if db is not None:
                        server._reopen_if_finalized(db, str(session.get("session_key") or ""))
            with contextlib.suppress(Exception):
                import hermes_undo
                hermes_undo.on_user_message_appended(session["session_key"])
            with contextlib.suppress(Exception):
                server._persist_branch_seed(session)
            # Handled provider failures also return through turn.end. Carry the runner's
            # actual disposition, not transcript text, back to the parent-owned queue receipt.
            terminal = {}
            session["_compute_host_transport"] = self._transport
            # JSON turns the queue's (submission time, text) tuples into lists. Only
            # queue frames carry this projection; ordinary rich input stays ordinary input.
            reply = frame.get("goal_reply", "" if frame.get("display_kind") else text)
            if queued_gen is not None:
                reply = tuple(reply) if isinstance(reply, list) and "goal_reply" in frame else ()
            accepted = server._run_prompt_submit(
                request_id, sid, session, text, display_kind=frame.get("display_kind") or None,
                auto_continue=frame.get("auto_continue", True),
                interactive_submit=bool(frame.get("interactive_submit", False)),
                goal_reply=reply,
                display_metadata=(frame.get("display_metadata")
                                  if isinstance(frame.get("display_metadata"), dict) else None),
                **({"terminal_callback": terminal.update} if frame.get("queue_input_id") else {}))
            run_thread = session.get("_run_thread")
            if run_thread is not None and hasattr(run_thread, "join"):
                while run_thread.is_alive():
                    run_thread.join(timeout=1.0)
                    if run_thread.is_alive() and frame.get("turn_id"):
                        self._emit_turn_activity(sid, session, frame["turn_id"], turn_started_at)
            with session["history_lock"]:
                meta = _history_meta(session)
                interrupted = bool(session.get("_turn_cancel_requested"))
            session_info = server._session_info(session.get("agent"), session)
            with self._progress_lock:
                self._progress_counter += 1
            self._reply(
                "turn.end", sid, request_id, **meta, interrupted=interrupted, ended_ns=now_ns(),
                **({"terminal_status": terminal.get("status", "failed"), "dispatch_refused": accepted is False}
                   if frame.get("queue_input_id") else {}),
                session_info=session_info, session_info_emitted=True)
        except (Exception, ConfigBackendUnavailable) as exc:  # health: allow BLE001 -- the turn's one reply (the outage is a SystemExit)
            with contextlib.suppress(Exception):
                from tui_gateway import server
                session = server._sessions.get(sid)
                if session is not None:
                    with session.get("history_lock", threading.Lock()):
                        session["running"] = False
                        server._clear_inflight_turn(session)
            self._reply("turn.error", sid, request_id, reason="exception", message=str(exc))

    def _emit_turn_activity(self, sid: str, session: dict, turn_id: str, started_at: float) -> None:
        # Observe the agent clock, never the host heartbeat. A reused agent's last
        # turn must not lend its activity to a new turn that has not made progress.
        activity_ns = None
        try:
            summary = session["agent"].get_activity_summary()
            stamped_at = summary.get("last_activity_at")
            elapsed = summary.get("seconds_since_activity")
            if stamped_at is not None and stamped_at >= started_at and elapsed is not None and elapsed >= 0:
                activity_ns = now_ns() - int(elapsed * 1_000_000_000)
        except Exception:
            logging.getLogger(__name__).debug("compute host activity unavailable sid=%s", sid, exc_info=True)
        # perf_counter is shared across local processes; queued frames and cached
        # samples age without requiring synchronized wall clocks in the parent.
        self._transport.write({"jsonrpc": "2.0", "method": "compute_host.activity", "params": {
            "session_id": sid, "turn_id": turn_id, "activity_ns": activity_ns}})

    def _ensure_server_session(self, server: Any, frame: dict[str, Any]) -> dict:
        sid = str(frame.get("sid") or "")
        session = server._sessions.get(sid)
        if session is not None:
            self._touch_session(session)
            session["transport"] = self._transport
            if frame.get("cols") is not None:
                session["cols"] = int(frame.get("cols") or 80)
            for key in ("cwd", "profile_home"):
                if frame.get(key):
                    session[key] = str(frame[key])
            if "explicit_cwd" in frame:
                session["explicit_cwd"] = bool(frame["explicit_cwd"])
        else:
            session = self._build_server_session(server, frame, sid)
        session["_compute_host_boot_id"] = self._boot_id
        # Read at this turn's admission (``sync_cards_toolset``): the app may have attached since the last.
        session[CLIENT_DRAWS_CARDS] = frame.get(CLIENT_DRAWS_CARDS) is True
        for key in ("attached_images", "attached_media"):
            if isinstance(frame.get(key), list):
                session[key] = list(frame.get(key) or [])
        # A model switch queued on the host side while this session was busy rides
        # the turn frame; adopt it here so the child's turn thread applies it via
        # _apply_pending_model_switch — in the child the live agent exists.
        if frame.get("pending_model_switch"):
            session["pending_model_switch"] = dict(frame["pending_model_switch"])
        return session

    def _build_server_session(self, server: Any, frame: dict[str, Any], sid: str) -> dict:
        """Build the agent under the frame's profile scope and register the session."""
        key = str(frame.get("session_key") or sid)
        history = frame.get("history") if isinstance(frame.get("history"), list) else []
        profile_home = str(frame.get("profile_home") or "")
        agent, session_db = self._construct_agent(server, frame, sid, key, profile_home)
        try:
            from tui_gateway.transport import bind_transport, reset_transport
            token = bind_transport(self._transport)
            try:
                server._init_session(
                    sid, key, agent, list(history), cols=int(frame.get("cols") or 80),
                    cwd=str(frame.get("cwd") or "") or None, session_db=session_db,
                    source=frame.get("source"), profile_home=profile_home or None, explicit_cwd=bool(frame.get("explicit_cwd")))
            finally:
                reset_transport(token)
        except Exception:
            logging.getLogger(__name__).warning("Session wiring failed", exc_info=True)
            # _init_session's side machinery (slash worker, approval notify) unavailable: keep a
            # minimal host-owned session rather than failing after the expensive agent build.
            server._sessions[sid] = {
                "agent": agent, "session_key": key, "history": list(history),
                "history_lock": threading.Lock(),
                "history_version": int(frame.get("history_version") or 0), "inflight_turn": None,
                "created_at": time.time(), "last_active": time.time(), "running": False,
                "attached_images": [], "image_counter": 0,
                "cwd": str(frame.get("cwd") or os.getcwd()), "cols": int(frame.get("cols") or 80),
                "explicit_cwd": bool(frame.get("explicit_cwd")),
                "slash_worker": None, "show_reasoning": server._load_show_reasoning(),
                "tool_progress_mode": server._load_tool_progress_mode(), "edit_snapshots": {},
                "tool_started_at": {}, "model_override": frame.get("model_override"),
                "source": server._resolve_session_source(frame.get("source")),
                "transport": self._transport}
        session = server._sessions[sid]
        session["_compute_host_boot_id"] = self._boot_id
        session["transport"] = self._transport
        # The host pipe names no login; the record carries the one the gateway stamped at creation.
        session["auth_user_id"] = frame.get("auth_user_id")
        for option in ("reasoning_config_override", "service_tier_override", "context_cwd_is_launch_artifact"):
            session[option] = frame.get(option)
        session["profile_home"] = profile_home or session.get("profile_home")
        if frame.get("model_override") is not None:
            session["model_override"] = frame.get("model_override")
        # See _ensure_server_session's existing-session branch — a queued model
        # switch crosses the process boundary and applies at this child's turn start.
        if frame.get("pending_model_switch"):
            session["pending_model_switch"] = dict(frame["pending_model_switch"])
        return session

    def _construct_agent(self, server, frame, sid, key, profile_home):
        from agent.runtime_scope import bind_profile_scope
        session_db = persistence = None
        owns_db = False
        with bind_profile_scope(profile_home) if profile_home else contextlib.nullcontext():
            try:
                if profile_home:
                    from persistence_assembly import open_persistence, profile_scope
                    # DEDICATED handle — ours only until _make_agent succeeds, then the agent owns
                    # it. A RAISING _make_agent is the one path where nothing takes it (``owns_db``).
                    session_db = open_persistence(profile_scope(home=Path(profile_home)), eager=True)
                    owns_db = True
                    persistence = server._persistence_beside(session_db)
                # This process never runs the dashboard's or stdio entry's MCP startup, and nothing else
                # here starts discovery: without it every MCP tool and ``ctx.call_mcp`` consumer (memory
                # recall) answers "unavailable" until someone reloads. Same call, same place (after the
                # profile scope is bound), as the in-process build in session_registry.
                try:
                    from tui_gateway.entry import ensure_mcp_discovery_started
                    ensure_mcp_discovery_started()
                except Exception:
                    logging.getLogger(__name__).warning("MCP discovery startup failed", exc_info=True)
                agent = server._make_agent(
                    sid, key, session_id=key, model_override=frame.get("model_override"),
                    reasoning_config_override=frame.get("reasoning_config_override"),
                    service_tier_override=frame.get("service_tier_override"),
                    platform_override=frame.get("source"),
                    cwd_override=str(frame.get("cwd") or "") or None,
                    context_cwd_is_launch_artifact=bool(
                        frame.get("context_cwd_is_launch_artifact", False)),
                    session_db=session_db, persistence=persistence, auth_user_id=frame.get("auth_user_id"),
                    client_draws_cards=frame.get(CLIENT_DRAWS_CARDS) is True)
                if server._transfer_db_to_agent(agent, session_db):
                    owns_db = False
            finally:
                if owns_db and session_db is not None:
                    with contextlib.suppress(Exception):
                        session_db.close()
                    server._release_persistence(persistence)
        return agent, session_db

    @staticmethod
    def _touch_session(session):
        with session.setdefault("_host_agent_lock", threading.RLock()):
            session["last_active"] = time.time()
            if restore := session.get("_host_restore"):
                restore()

    def _restore_agent(self, server, sid, session):
        """Keep the child's authoritative history and borrowed lease across cold turns."""
        key = session["session_key"]
        agent, _ = self._construct_agent(server, session, sid, key, session.get("profile_home"))
        with server._session_profile_runtime_scope(session, hydrate_secrets=False):
            session["agent"] = agent
            try:
                server._wire_session_agent(sid, key, agent)
            except BaseException:
                session["agent"] = None
                agent._end_session_on_close = False
                agent.close()
                raise
            session.pop("_host_restore", None)

    def _evict_idle_agent(self, server, sid, session, cutoff):
        with session.setdefault("_host_agent_lock", threading.RLock()):
            if not _idle_candidate(session, cutoff):
                return False
            with server._session_profile_runtime_scope(session, hydrate_secrets=False):
                with session["history_lock"]:
                    if (_host_open_work(server, sid, session) or server._sessions.get(sid) is not session
                            or not _idle_candidate(session, cutoff)):
                        return False
                    agent = session["agent"]
                    agent._end_session_on_close = False
                    session["agent"] = None
                    session["_host_restore"] = lambda: self._restore_agent(server, sid, session)
                # close() releases clients, children and the dedicated DB. Do
                # not finalize the UI session or close the parent's lease.
                agent.close()
                return True

    def evict_idle_agents(self, now: float | None = None) -> int:
        from tui_gateway import server
        if server._SESSION_TTL_S <= 0 or self._closed.is_set():
            return 0
        cutoff = (time.time() if now is None else now) - server._SESSION_TTL_S
        with self._turn_futures_lock:
            live = set(self._turn_futures.values())
        with server._sessions_lock:
            candidates = [(sid, s) for sid, s in server._sessions.items()
                          if sid not in live and s.get("_compute_host_boot_id") == self._boot_id
                          and _idle_candidate(s, cutoff)]
        count = 0
        for sid, session in candidates:
            try:
                count += self._evict_idle_agent(server, sid, session, cutoff)
            except (Exception, ConfigBackendUnavailable):  # health: allow BLE001 -- unknown work status pins the agent
                logging.getLogger(__name__).warning("Compute host idle eviction failed", exc_info=True)
        return count

    def _handle_reload_mcp(self, frame: dict[str, Any]) -> None:
        def body(server: Any, sid: str, request_id: Any) -> None:
            resp = server.handle_request({
                "id": request_id, "method": "reload.mcp",
                "params": {"session_id": sid, "confirm": True}})
            self._reply("reload_mcp.ack", sid, request_id, response=resp)
        self._guarded(frame, "control.error", body)

    def _handle_control(self, frame: dict[str, Any]) -> None:
        route_name = str(frame.get("route_name") or "")

        def body(server: Any, sid: str, request_id: Any) -> None:
            route = MUTATOR_ROUTE_TABLE.get(route_name)
            session = server._sessions.get(sid)
            if session is not None:
                with session["history_lock"]:
                    _adopt_history_cut(session, frame)
            error = (f"unclassified route: {route_name}" if route is None
                     else "session not found" if session is None
                     else "session busy" if route == "idle-gated" and session.get("running")
                     else None)
            if error:
                self._reply("control.error", sid, request_id, message=error)
            elif route_name == "reload.mcp":
                self._handle_reload_mcp({**frame, "type": "reload_mcp"})
            else:
                ack = self._control_ack(server, frame, session)
                if "error" in ack:
                    self._reply("control.error", sid, request_id, message=ack["error"],
                                **({"code": c} if (c := ack.get("code")) else {}))
                else:
                    self._reply("control.ack", sid, request_id, route_name=route_name, **ack)

        def on_error(sid: str) -> None:
            if route_name in {"session.compress", "slash.compress"}:
                # The compress mirror defers the context-engine boundary notification until the
                # host commits; discard it so it can't fire against a rejected boundary later
                # (finalize is exactly-once, so a no-op if the mirror already emitted it).
                with contextlib.suppress(Exception):
                    from tui_gateway import server as _server
                    from agent.conversation_compression import (
                        finalize_context_engine_compression_notification as _finalize)
                    _agent = (_server._sessions.get(sid) or {}).get("agent")
                    if _agent is not None:
                        _finalize(_agent, committed=False)
        self._guarded(frame, "control.error", body, on_error=on_error)

    def _control_ack(self, server: Any, frame: dict[str, Any], session: dict) -> dict:
        """control.ack payload for one classified route, or ``{"error": message}``."""
        sid = str(frame.get("sid") or "")
        route_name = str(frame.get("route_name") or "")
        command = str(frame.get("command") or "")
        if route_name == "prompt.suggestion.shown":
            from agent.prompt_suggestion import note_shown, note_shown_for_session
            turn_id_raw = frame.get("turn_id")
            turn_id = turn_id_raw if isinstance(turn_id_raw, str) and turn_id_raw else None
            recorded = note_shown(session.get("agent"), turn_id)
            if turn_id:
                profile_id = str(session.get("profile_home") or "")
                session_key = str(session.get("session_key") or sid)
                recorded = note_shown_for_session(
                    session_key, turn_id, profile_id=profile_id, require_pending=not recorded
                ) or recorded
            return {"recorded": bool(recorded)}
        if route_name in {"session.save", "session.compress"}:
            params = {"session_id": sid}
            if route_name == "session.compress":
                focus_topic = command.removeprefix("/compress").strip()
                if focus_topic:
                    params["focus_topic"] = focus_topic
            response = server._methods[route_name](frame.get("request_id"), params)
            if "error" in response:
                failure = _CONTROL_FAILURES[route_name]
                return {"error": str(response["error"].get("message") or failure), "code": response["error"].get("code")}
            ack = {"result": response.get("result") or {}}
            if route_name == "session.save":
                return ack
            with session["history_lock"]:
                ack.update(_history_meta(session))
        else:
            if route_name == "slash.refine":
                parts = command.lstrip("/").split(maxsplit=1)
                focus = parts[1] if len(parts) > 1 else ""
                output = server._live_slash_command_output(sid, session, "refine", focus) or ""
            else:
                output = server._mirror_slash_side_effects(sid, session, command) if command else ""
            with session["history_lock"]:
                messages = server._history_to_messages(list(session.get("history") or []), profile_home=session.get("profile_home"))
                ack = {"output": output, **_history_meta(session), "messages": messages}
        ack["session_info"] = server._session_info(session.get("agent"), session)
        return ack

    def _live_turns(self) -> list[concurrent.futures.Future]:
        with self._turn_futures_lock:
            return [f for f in self._turn_futures if not f.done()]

    def _heartbeat_loop(self) -> None:
        while not self._closed.wait(self._heartbeat_secs):
            active_turns = len(self._live_turns())
            with self._progress_lock:
                counter = self._progress_counter
            self.emit({
                "type": "hb", "active_turns": active_turns, "progress_counter": counter,
                "rss_mb": _rss_mb(os.getpid())})
            # No event loop here, so no watchdog drains these. A failed log write must not stop the heartbeat: the
            # supervisor would kill a healthy host.
            with contextlib.suppress(Exception):
                GC_PAUSES.log_pauses(logger, "compute_host")
            # Keep slow provider cleanup off the heartbeat and stdin threads.
            if not active_turns and (self._eviction_pass is None or self._eviction_pass.done()):
                self._eviction_pass = self._executor.submit(self.evict_idle_agents)

    def _parent_guard_loop(self) -> None:
        while not self._closed.wait(1.0):
            ppid = os.getppid()
            if ppid in {0, 1} or (self._parent_pid and ppid != self._parent_pid):
                self.emit({"type": "orphan", "old_ppid": self._parent_pid, "ppid": ppid})
                self.shutdown(reason="orphan")
                os._exit(0)


def _adopt_history_cut(session: dict, frame: dict[str, Any]) -> None:
    """Take the history the parent cut the chat to; caller holds history_lock. A turn re-reads the store, but
    /compress summarizes this list, and a turn that dies first would leave the dropped turns in it."""
    if frame.get("history_cut") and not session.get("running"):
        session["history"] = list(frame["history"])
        session["history_version"] = int(session.get("history_version", 0)) + 1


def _history_meta(session: dict) -> dict[str, Any]:
    """Transcript identity for turn.end / control.ack frames; caller holds history_lock."""
    return {
        **({"boot_id": session["_compute_host_boot_id"]} if session.get("_compute_host_boot_id") else {}),
        "session_key": str(session.get("session_key") or ""),
        "history_version": int(session.get("history_version", 0)),
        "message_count": len(session.get("history") or [])}


def _rss_mb(pid: int) -> float:
    try:
        out = subprocess.check_output(
            ["ps", "-o", "rss=", "-p", str(pid)], text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2).strip()
        return int(out.splitlines()[-1].strip()) / 1024.0 if out else 0.0
    except Exception:
        return 0.0


def _default_workers() -> int:
    try:
        return max(2, int(os.environ.get("HERMES_TUI_RPC_POOL_WORKERS") or "8"))
    except (TypeError, ValueError):
        return 8


def run_host(stdin: Any = None, stdout: Any = None) -> None:
    stop_timing_gc, resume_gc = GC_PAUSES.install(), pause_boot_gc()  # paused until ``tune_child_gc``
    try:
        _serve_host(stdin, stdout)
    finally:
        resume_gc()
        stop_timing_gc()


def _serve_host(stdin: Any, stdout: Any) -> None:
    os.environ["HERMES_COMPUTE_HOST_CHILD"] = "1"
    # JSONL framing is byte-oriented; avoid text-stream read-ahead on Windows pipes.
    stdin = stdin if stdin is not None else getattr(sys.stdin, "buffer", sys.stdin)
    host = ComputeHost(stdout=stdout or sys.stdout)
    shutting_down = threading.Event()
    # No client is connected to this process: session-less broadcasts (``broadcast_plugin_event``
    # from a plugin tool/hook running in the isolated turn) ride the host pipe to the parent
    # gateway, which fans them out to its clients (compute_host_bridge._relay_compute_host_rpc).
    from tui_gateway import server
    server.register_live_transport(host._transport)

    def _signal_handler(_signum, _frame) -> None:
        if shutting_down.is_set():
            return
        shutting_down.set()
        host.shutdown(reason="sigterm")
        raise SystemExit(0)
    with contextlib.suppress(Exception):
        signal.signal(signal.SIGTERM, _signal_handler)
        signal.signal(signal.SIGINT, _signal_handler)
    undo_gc_tuning = tune_child_gc(logger)  # before ``hello``, which tells the parent that frames get answered now
    host.emit({
        "type": "hello", "host_pid": os.getpid(), "boot_id": host._boot_id,
        "build_sha": _build_sha(), "cwd": os.getcwd(),
        "hermes_home": os.environ.get("HERMES_HOME", "")})

    def _reader() -> None:
        for raw in stdin:
            if host._closed.is_set():
                break
            try:
                frame = json.loads(raw)
            except json.JSONDecodeError as exc:
                host.emit({"type": "error", "message": f"invalid json: {exc}"})
                continue
            if not isinstance(frame, dict):
                host.emit({"type": "error", "message": "frame must be an object"})
                continue
            host.handle_frame(frame)
            if frame.get("type") == "shutdown":
                os._exit(0)
            if host._closed.is_set():
                break
    reader = threading.Thread(target=_reader, name="compute-host-control-reader", daemon=True)
    reader.start()
    try:
        while not host._closed.wait(0.2):
            if not reader.is_alive():
                break
    finally:
        server.unregister_live_transport(host._transport)
        host.shutdown(reason="stdin_closed", wait=2.0)
        undo_gc_tuning()


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(description="Dashboard compute-host process").parse_args(argv)
    # Attach agent.log / errors.log file handlers (never stdout, which carries JSONL frames)
    # so compute-host GC pauses, freeze, and refreeze telemetry reach agent.log.
    with contextlib.suppress(Exception):
        from hermes_logging import setup_logging
        setup_logging()
    run_host()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
