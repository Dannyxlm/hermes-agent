"""Background-process launch path: ``terminal(background=true)`` spawns a tracked
process via the process registry (Popen locally, ``env.execute`` in a sandbox),
stamps gateway routing metadata for completion / watch-pattern notifications and
returns the JSON result. Lazy ``tools.terminal_tool`` imports keep the origin's
monkeypatch points authoritative.
"""

import json
import logging
import sys
from typing import Any, List, Optional

from agent.delegation_context import is_delegated_child_context, is_delegated_child_process_context
from gateway.session_context import async_delivery_supported, get_session_env
from gateway.session_finite import current_continuation, is_finite_turn
from terminal_backends import process_registry as processes
from terminal_backends.environment_foreground import ForegroundHandoff
from terminal_backends.hosted_scope import hosted_scope
from tools.builtin.files.tracking import is_programmatic_read
from tools.process_waits import ARMED, EXITED, NOT_NEEDED, arm_for_turn, finished_result, refusal_note, thread_owned_turn
from tools.terminal_tool_result import _cwd_fallback_note
from utils import env_var_enabled, is_truthy_value
from tools.user_device.routes import current_call

logger = logging.getLogger("tools.terminal_tool")

# A silent background process (no notify_on_complete / watch_patterns) is right
# only for servers/watchers; for bounded tasks the agent almost always wanted a
# notification and forgot the flag, so nudge it (cheap false positive).
_SILENT_BACKGROUND_HINT = (
    'background=true without notify=true means this process runs SILENTLY — you '
    'will not be told when it exits. If this is a bounded task (test suite, build, CI poller, '
    'deploy, anything with a defined end), you almost certainly wanted notify=true '
    'so the system pings you on exit. Re-launch with notify=true, or block on it with '
    "process_manage(action='wait', session_id=..., timeout=...) to learn the outcome. Only "
    'ignore this hint for genuine long-lived processes that never exit (servers, watchers, '
    'daemons).'
)

# Homebrewed CI pollers built on `gh pr view --json statusCheckRollup` or
# `gh pr checks | jq` fail silently in known ways (block-buffered stdout never
# reaches capture, jq null-key edge cases exit the loop, conclusion-vs-status
# confusion declares all-green early, TTY-only banners never appear piped).
# Detector is deliberately narrow: the canonical column-2 awk poller is fine.
_HOMEBREW_CI_POLLER_HINT = (
    'This looks like a homebrewed CI poller built from `gh pr view --json statusCheckRollup` '
    'and/or `gh pr checks | jq`. That shape has burned us repeatedly in hermes-agent dev work '
    '(PRs #31329, #31448, #31695, #31709, #31745, #32264, #33131) — stdout buffering kills '
    'output capture, jq null-key edge cases silently exit the loop, conclusion-vs-status field '
    'confusion exits early with bogus all-green verdicts, TTY-only summary banners never '
    'appear when piped. Use the canonical snippets in the green-ci-policy skill instead: the '
    'exit-code-driven `gh pr checks $PR >/dev/null` (rc 0 = green, 8 = pending, else fail) for '
    'exit-on-first-fail behavior, or the column-2 awk-on-tabs poller (`awk -F"\\t" '
    '"$2==\\"pending\\""`) for sharded matrices. Load '
    "skill_view(name='github/hermes-agent-dev', file_path='references/green-ci-policy.md') for "
    'the verbatim snippets. If you must roll a custom loop with rich structured output, write '
    "each tick to a known file (`tee -a $TMPDIR/ci.log`) and rely on `process_manage(action='log')` to "
    'read THAT file — do not rely on background-process stdout capture for line-buffered shell '
    'loops.'
)

# A foreground call whose only backgrounding was a trailing `&` is spawned as background=true.
_AUTO_BACKGROUND_NOTE = (
    "Ran in the background (the trailing & was converted to background=true; Hermes tracks the "
    "process). Do NOT re-run it. Use process_manage (poll/log/wait/kill, session_id above) to check it."
)

_ASYNC_UNSUPPORTED_NOTE = (
    'notify_on_complete / watch_patterns are not available in this session — it cannot receive '
    'an async completion after the turn ends (a one-shot runner such as `hermes -z`, a /bg '
    'background task, a cron job, a Kanban worker, a hosted agent, a stateless HTTP endpoint, or a thread that '
    "cannot be continued: a subagent's turn in one, or threads.waiting: false). The process is running in the "
    "background; block on its result with process_manage(action='wait', session_id=..., timeout=120), "
    "repeating the wait while it runs, instead of polling."
)

# A finite run's turn waits for its own notify_on_complete processes before it ends.
_FINITE_DELIVERY_NOTE = (
    "This is a one-shot run: when you end your turn, Hermes waits for this process and gives you its exit code "
    "and output before the run finishes. Do NOT poll it; do other work or end your turn."
)

# Each would start a turn in the thread that no wait accounts for, so its lead would hear "done" too early.
_THREAD_WATCH_NOTE = (
    "watch_patterns do nothing in a thread another chat opened: only a process's exit can continue it. Use "
    "notify=true, or check the output with process_manage(action='poll')."
)
_THREAD_HEARTBEAT_NOTE = "heartbeats do nothing in a thread another chat opened: only a process's exit can continue it"

# proc_session attribute -> HERMES_SESSION_* env var carrying it.
_ROUTING_FIELDS = (
    ("watcher_chat_id", "HERMES_SESSION_CHAT_ID"),
    ("watcher_user_id", "HERMES_SESSION_USER_ID"),
    ("watcher_user_name", "HERMES_SESSION_USER_NAME"),
    ("watcher_thread_id", "HERMES_SESSION_THREAD_ID"),
    ("watcher_message_id", "HERMES_SESSION_MESSAGE_ID"),
    # The spawning conversation's session-db id lets the gateway's completion
    # pre-flight drop the notification if the user closed this session (/new)
    # before the process finished, instead of injecting it into the NEW one.
    ("parent_session_id", "HERMES_SESSION_ID"),
)


def _looks_like_homebrew_ci_poller(command: str) -> bool:
    has_gh = "gh pr view" in command or "gh pr checks" in command
    has_jq = " jq " in command or "| jq" in command or "$(jq" in command
    # `gh pr checks` doesn't emit JSON, so piping it to jq is confused intent.
    return "statusCheckRollup" in command or (has_gh and has_jq)


def _stamp_gateway_routing(proc_session, get_session_env) -> None:
    """Copy the spawning chat's routing metadata onto the process session so
    completion / watch notifications reach the right chat/thread."""
    platform = get_session_env("HERMES_SESSION_PLATFORM", "")
    if not platform:
        return
    proc_session.watcher_platform = platform
    for attr, var in _ROUTING_FIELDS:
        setattr(proc_session, attr, get_session_env(var, ""))


def _spawn(process_registry, *, env, env_type, command, cwd, effective_task_id, task_id,
           session_key, effective_pty, persist_on_release: bool = False, allow_cwd_fallback: bool = False):
    from tools.user_device.binding import current_process_owner  # health: allow PLC0415 -- breaks circular import with tools.terminal_tool
    # The device environment is shared by a chat and its children, not the owner of their jobs.
    call = current_call.get() if env_type == "device" else None
    if call is not None and call.active:
        task_id = call.owner_task_id
    owner = current_process_owner() or task_id or effective_task_id
    common = dict(command=command, cwd=cwd, task_id=effective_task_id,
                  owner_task_id=owner, session_key=session_key,
                  persist_on_release=persist_on_release)
    if env_type == "local":
        return process_registry.spawn_local(
            env_vars=env.env if hasattr(env, 'env') else None, use_pty=effective_pty,
            restore_login_path=True, **common)
    session = process_registry.spawn_via_env(env=env, allow_cwd_fallback=allow_cwd_fallback, **common)
    if call is not None and call.active:
        call.background_id = session.id
    return session


def session_accepts_notify() -> bool:
    """Whether a spawn in this session keeps its notify request (:func:`_apply_async_support`)."""
    # A hosted agent's process is invisible outside its scope. A turn that works for a thread's
    # brief may end early only when the brief can be recorded as waiting (``process_waits``);
    # otherwise its lead would be told "done" while the process still runs.
    if not async_delivery_supported() or hosted_scope() is not None:
        return False
    return not thread_owned_turn() or (current_continuation().mode == "processes" and not is_delegated_child_context())


def _apply_async_support(proc_session, result_data, notify_on_complete, watch_patterns):
    """Sessions that can't route a completion back after the turn ends (stateless HTTP, one-shot
    Kanban workers, non-continuable thread turns) drop the flags and tell the agent to wait. A
    finite turn keeps ``notify_on_complete``: it waits for the completion itself before ending
    (``agent.turn_finite_completions``). Otherwise stamp gateway routing. Returns (notify, watch_patterns)."""
    if watch_patterns and thread_owned_turn():
        result_data["watch_patterns_ignored"] = _THREAD_WATCH_NOTE
        watch_patterns = None
    if not (notify_on_complete or watch_patterns):
        return notify_on_complete, watch_patterns
    from tools.process_registry_wait_policy import finite_turn_delivers_completions  # health: allow PLC0415 -- lazy import
    # The finite stop gate takes this completion; the gateway watcher is held until the turn ends
    # (a completion taken by then is consumed), so one exit is never delivered twice.
    if notify_on_complete and not thread_owned_turn() and finite_turn_delivers_completions():
        from gateway.session_finite import hold_for_finite_turn  # health: allow PLC0415 -- lazy import
        result_data["completion_delivery"] = _FINITE_DELIVERY_NOTE
        hold_for_finite_turn(proc_session)
        if async_delivery_supported():
            _stamp_gateway_routing(proc_session, get_session_env)
        return notify_on_complete, watch_patterns
    if session_accepts_notify():
        _stamp_gateway_routing(proc_session, get_session_env)
        return notify_on_complete, watch_patterns
    result_data["notify_on_complete"] = False
    result_data["notify_unsupported"] = _ASYNC_UNSUPPORTED_NOTE
    logger.info("background proc %s: async delivery unsupported on this "
                "session; notify_on_complete/watch_patterns disabled", proc_session.id)
    return False, None


def _wire_notifications(process_registry, proc_session, result_data, *, notify, watch_patterns, heartbeat_seconds,
                        session_key) -> None:
    """Arm what the spawn asked for and this session can deliver, and tell the agent which it got. A process that
    already ended returns its result here."""
    state = arm_for_turn(process_registry, proc_session, started_here=True) if notify else NOT_NEEDED
    if state == EXITED:
        result_data.update(finished_result(process_registry, proc_session), notify_on_complete=False)
        return
    if state not in (NOT_NEEDED, ARMED):
        result_data.update(notify_on_complete=False, notify_unsupported=refusal_note(state))
        notify = False
    if notify:
        # Not a bare flag write: a command that already exited would never queue its notice.
        process_registry.arm_completion_notice(proc_session)
        result_data["notify_on_complete"] = True
        if proc_session.watcher_platform:
            _register_completion_watcher(process_registry, proc_session, session_key)
        if state == ARMED:
            process_registry._write_checkpoint()  # a gateway that crashes now still knows whom the result is for
        if is_delegated_child_context():
            result_data["notify_on_complete"] = False
            result_data["subagent_note"] = _SUBAGENT_NOTIFY_NOTE
    _wire_heartbeat(process_registry, proc_session, result_data, heartbeat_seconds, notify)
    if watch_patterns:
        proc_session.watch_patterns = list(watch_patterns)
        result_data["watch_patterns"] = proc_session.watch_patterns


def _wire_heartbeat(process_registry, proc_session, result_data, heartbeat_seconds, notify) -> None:
    """Heartbeats ride the same delivery path as the completion notice, so they are only armed where
    that notice can actually reach the agent."""
    if not heartbeat_seconds:
        return
    if thread_owned_turn():
        result_data["heartbeat_ignored"] = _THREAD_HEARTBEAT_NOTE
    elif "completion_delivery" in result_data:
        # A finite turn's stop gate delivers the completion only; nothing routes a heartbeat.
        result_data["heartbeat_ignored"] = "heartbeats are not delivered in a one-shot run"
    elif not notify:
        result_data["heartbeat_ignored"] = "heartbeat needs notify=true delivery, which this session cannot receive"
    elif not is_delegated_child_context():
        result_data["heartbeat_seconds"] = process_registry.arm_heartbeat(proc_session, heartbeat_seconds)


def _register_completion_watcher(process_registry, proc_session, session_key) -> None:
    """Gateway mode: register a fast watcher so completion triggers a new
    agent turn (CLI mode uses the completion_queue directly).

    Armed on the live gateway loop right away: the post-turn drain alone leaves a
    process that finishes while its launching turn is still running unwatched, and
    the chat mute for as long as that turn lasts (#112033). Before the gateway
    serves, or while it stops, the descriptor waits in ``pending_watchers`` for the
    startup / post-turn drain instead."""
    proc_session.watcher_interval = 5
    watcher = {
        "session_id": proc_session.id, "check_interval": 5, "session_key": session_key,
        "platform": proc_session.watcher_platform,
        **{attr.removeprefix("watcher_"): getattr(proc_session, attr)
           for attr, _ in _ROUTING_FIELDS[:-1]},
        "notify_on_complete": True, "parent_session_id": proc_session.parent_session_id,
    }
    runner_ref = getattr(sys.modules.get("gateway.run"), "_gateway_runner_ref", None)
    runner = runner_ref() if callable(runner_ref) else None
    if runner is not None and runner.arm_process_watcher(watcher):
        return
    process_registry.pending_watchers.append(watcher)


def spawn_background_process(
    *, command: str, env: Any, env_type: str, effective_task_id: str, task_id: Optional[str],
    session_key: str, workdir: Optional[str], cwd: str, effective_pty: bool,
    cwd_key: Optional[str] = None,
    notify_on_complete: bool, watch_patterns: Optional[list[str]], approval_note: Optional[str],
    completion_output_chars: int = 0,
    pty_disabled_reason: Optional[str],
    heartbeat_seconds: int = 0,
    persist_on_release: bool = False,
    mounted_host: Optional[str] = None,
    auto_backgrounded: bool = False,
) -> str:
    """Spawn *command* as a tracked background process and return the JSON result.

    ``auto_backgrounded`` marks a trailing-`&` conversion: the result carries the conversion note
    and skips the silent-background hint, whose "re-launch" advice would start a second copy.

    Never inline-polls ``is_interrupted()``: the spawn detaches and returns
    exit_code 0 immediately, so the stale-interrupt kill cannot occur here.
    """
    process_registry = processes.process_registry
    from tools.terminal_tool import (
        _redact_terminal_error_text, _resolve_command_cwd, _resolve_notification_flag_conflict,
    )

    effective_cwd = _resolve_command_cwd(
        workdir=workdir, default_cwd=cwd, session_key=cwd_key or session_key, env_type=env_type,
        mounted_host=mounted_host if mounted_host is not None else getattr(env, "host_cwd", None),
        env=env,
    )
    try:
        proc_session = _spawn(
            process_registry, env=env, env_type=env_type, command=command, cwd=effective_cwd,
            effective_task_id=effective_task_id, task_id=task_id, session_key=session_key,
            effective_pty=effective_pty, persist_on_release=persist_on_release,
            allow_cwd_fallback=not workdir,  # a named workdir is refused, never swapped for a parent
        )
        result_data = {"output": "Background process started", "session_id": proc_session.id,
                       "pid": proc_session.pid, "exit_code": 0, "error": None}
        if persist_on_release:
            result_data["persist_on_release"] = True
        if effective_cwd:
            from terminal_backends.local import _msys_to_windows_path
            # spawn_local resolves a dead cwd itself; spawn_via_env records where the sandbox fell back.
            used = getattr(proc_session, "cwd", None)
            if used and used not in (effective_cwd, _msys_to_windows_path(effective_cwd)):
                result_data["cwd_fallback"] = _cwd_fallback_note({"requested": effective_cwd, "used": used})
        if approval_note:
            result_data["approval"] = approval_note
        if pty_disabled_reason:
            result_data["pty_note"] = pty_disabled_reason
        if auto_backgrounded:
            result_data["auto_backgrounded"] = _AUTO_BACKGROUND_NOTE
        elif not notify_on_complete and not watch_patterns:
            result_data["hint"] = _SILENT_BACKGROUND_HINT
        if command and _looks_like_homebrew_ci_poller(command):
            existing = result_data.get("hint", "")
            result_data["hint"] = (existing + "\n\n" + _HOMEBREW_CI_POLLER_HINT if existing
                                   else _HOMEBREW_CI_POLLER_HINT)

        notify_on_complete, watch_patterns = _apply_async_support(
            proc_session, result_data, notify_on_complete, watch_patterns)
        watch_patterns, conflict_note = _resolve_notification_flag_conflict(
            notify_on_complete=bool(notify_on_complete), watch_patterns=watch_patterns, background=True,
        )
        if conflict_note:
            logger.warning("background proc %s: %s", proc_session.id, conflict_note)
            result_data["watch_patterns_ignored"] = conflict_note
        if notify_on_complete and completion_output_chars:
            proc_session.completion_output_chars = int(completion_output_chars)
        _wire_notifications(process_registry, proc_session, result_data, notify=notify_on_complete,
                            watch_patterns=watch_patterns, heartbeat_seconds=heartbeat_seconds, session_key=session_key)
        return json.dumps(result_data, ensure_ascii=False)
    except Exception as e:
        return json.dumps({
            "output": "", "exit_code": -1,
            "error": _redact_terminal_error_text(f"Failed to start background process: {e}"),
        }, ensure_ascii=False)


_SUBAGENT_NOTIFY_NOTE = (
    "You are a subagent: this process's completion notice will NOT reach your parent, and the process is killed when "
    "you finish. Before you finish, either wait for it (process_manage wait), kill it, or hand it to your parent with "
    "process_manage(action='handoff', session_id=..., data='<purpose>') so the parent receives its completion. For CI "
    "watchers prefer returning the fact (PR number, SHA) and letting the parent watch."
)

_YIELDED_NOTE = (
    "The user sent a message while this command was running, so it was moved to the "
    "background WITHOUT being killed and is still running. You will be notified when it "
    "exits (notify_on_complete). Read the user's message and respond to it now; use "
    "process_manage(action='poll'|'wait'|'log', session_id=...) to check on this command."
)
_YIELDED_SILENT_NOTE = (
    "The user sent a message while this command was running, so it was moved to the "
    "background WITHOUT being killed and is still running. Read the user's message and respond to it now. "
)


def has_interactive_surface() -> bool:
    # A NUL sentinel distinguishes "never bound in this task" (classic CLI) from "" (explicitly
    # cleared or bound without a chat surface, e.g. standalone ACP), so ambient HERMES_INTERACTIVE=1
    # cannot override an explicit empty-surface binding.
    platform = get_session_env("HERMES_SESSION_PLATFORM", "\x00")
    source = get_session_env("HERMES_SESSION_SOURCE", "\x00")
    unbound = platform == "\x00" and source == "\x00"
    has_surface = (
        (platform if platform != "\x00" else "")
        or (source if source != "\x00" else "")
        or (unbound and env_var_enabled("HERMES_INTERACTIVE"))
    )
    return bool(has_surface)


_TIMEOUT_LIFETIME_SECONDS = 7200
_TIMEOUT_NOTE = (
    "The foreground timeout elapsed. The original process moved to the background. Do not re-run it. "
    "It may hold locks or ports for up to 2h. "
)


def _can_adopt_timeout() -> bool:
    if (is_truthy_value(get_session_env("HERMES_CRON_SESSION", "")) or is_finite_turn()
            or is_programmatic_read() or hosted_scope() is not None):
        return False
    if is_delegated_child_process_context():
        return True
    return has_interactive_surface() and session_accepts_notify()


def yield_to_background_handler(
    *, command: str, env_type: str, cwd: Optional[str], effective_task_id: str,
    task_id: Optional[str], session_key: str, on_timeout: str = "background",
):
    """Local commands can transfer their live pipe on redirect or an eligible timeout."""
    if env_type != "local":
        return None
    process_registry = processes.process_registry

    def _handler(proc, output_so_far, held_back, handoff, timed_out):
        helper = timed_out and is_delegated_child_process_context()
        in_thread = thread_owned_turn() and not helper
        notify = not helper and not in_thread and async_delivery_supported()
        note = _YIELDED_NOTE if notify else _YIELDED_SILENT_NOTE + _ASYNC_UNSUPPORTED_NOTE
        timeout_notify_note = _TIMEOUT_NOTE + "Wait for the completion notice or inspect it with process_manage."
        if timed_out:
            if helper:
                note = _TIMEOUT_NOTE + _SUBAGENT_NOTIFY_NOTE
            elif notify:
                note = timeout_notify_note
            else:
                note = _TIMEOUT_NOTE + "Use process_manage(action='poll'|'log'|'wait'|'kill', session_id=...) to inspect or wait for it."
        receipt = dict(output=output_so_far, returncode=None, yielded_note=note,
                       timeout_adoption=timed_out, notify_on_complete=notify)

        def prepare(session):
            if notify:
                from tools.process_registry_wait_policy import finite_turn_delivers_completions  # health: allow PLC0415
                if finite_turn_delivers_completions():
                    from gateway.session_finite import hold_for_finite_turn  # health: allow PLC0415
                    hold_for_finite_turn(session)
                _stamp_gateway_routing(session, get_session_env)
                if session.watcher_platform:
                    session.watcher_interval = 5  # include delivery in the first checkpoint

        session = process_registry.adopt_local(
            proc, command=command, cwd=cwd, task_id=effective_task_id,
            owner_task_id=task_id or effective_task_id, session_key=session_key,
            output_so_far=output_so_far + held_back, notify_on_complete=notify,
            persist_on_release=timed_out and not helper, handoff=handoff, receipt=receipt, prepare=prepare,
            max_lifetime_seconds=_TIMEOUT_LIFETIME_SECONDS if timed_out else None)
        result = dict(handoff.result)
        if in_thread:
            state = _arm_yielded(process_registry, session, session_key)
            if state == EXITED:
                exit_code = finished_result(process_registry, session).get("exit_code")
                return {"output": session.output_buffer, "returncode": exit_code}
            result["notify_on_complete"] = state == ARMED
            if state == ARMED:
                result["yielded_note"] = timeout_notify_note if timed_out else _YIELDED_NOTE
            else:
                result["yielded_note"] = (_TIMEOUT_NOTE if timed_out else _YIELDED_SILENT_NOTE) + refusal_note(state)
        elif session.watcher_platform:
            _register_completion_watcher(process_registry, session, session_key)
        return result

    return ForegroundHandoff(_handler, process_registry._lock, on_timeout == "background" and _can_adopt_timeout())


def _arm_yielded(process_registry, session, session_key) -> str:
    if not session_accepts_notify():
        return "subagent" if is_delegated_child_context() else "waiting_off"
    _stamp_gateway_routing(session, get_session_env)
    state = arm_for_turn(process_registry, session, started_here=True)
    if state == ARMED:
        if session.watcher_platform:
            _register_completion_watcher(process_registry, session, session_key)
        process_registry._write_checkpoint()
    return state


def yielded_reply(result: dict) -> str:
    """The tool result of a foreground command handed to the background: it has no exit status yet."""
    fallback = _cwd_fallback_note(result.get("cwd_fallback"))
    return json.dumps({
        "output": result.get("output", ""), "exit_code": None, "error": None,
        "status": "moved_to_background_on_timeout" if result.get("timeout_adoption") else "yielded_to_background",
        "session_id": result["yielded_session_id"],
        "pid": result.get("pid"), "notify_on_complete": result["notify_on_complete"],
        "note": result["yielded_note"], **({"cwd_fallback": fallback} if fallback else {}),
    }, ensure_ascii=False)
