"""Supervisor for the dashboard compute-host child: with ``dashboard.turn_isolation``
agent turns run in one persistent ``python -m tui_gateway.compute_host`` child so heavy
agent threads do not contend with the serving process' event loop for the GIL.

The supervisor owns one child (one *generation*) unless a caller asks for a zero-kill
handoff: ``handoff_generation()`` boots a second child, moves new turns to it, and leaves the
first one draining until it owes nothing. Nothing on the live path calls it."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home
from hermes_cli._startup_fast import project_root_str
from hermes_cli._subprocess_compat import pid_exists_stdlib
from hermes_platform.resolver.git import inspect_git
from terminal_backends.local import hermes_subprocess_env

logger = logging.getLogger(__name__)

MUTATOR_ROUTE_TABLE: dict[str, str] = {
    "prompt.submit": "turn-path", "session.interrupt": "turn-path", "reload.mcp": "run-concurrent",
    "prompt.suggestion.shown": "run-concurrent",
    "session.save": "run-concurrent", "session.compress": "idle-gated",
    "prompt.submit.truncate": "idle-gated", "slash.model": "idle-gated",
    "slash.personality": "idle-gated", "slash.prompt": "idle-gated", "slash.compress": "idle-gated",
    "slash.refine": "idle-gated",
    "session.reset": "idle-gated", "session.history.reload": "idle-gated",
    "slash.retry": "idle-gated"}

_REGISTRY_NAME = "dashboard-compute-host.json"
_RESPAWN_WINDOW_SECS = 300.0
_SHUTDOWN_TIMEOUT_SECS = 10.0
_UNCERTAIN_SEND_SETTLE_SECS = 30.0

# A cold host imports the agent stack before its hello (~1.3s idle, 5s+ on a loaded box).
_HELLO_TIMEOUT_SECS = 10.0
# Late control-ack handlers: a compress that outlives its RPC waiter can run for the full
# compression ceiling plus a stall-fallback retry, so keep registrations past that — bounded.
# See #97948.
_LATE_CONTROL_TTL_SECS = 1800.0
_LATE_CONTROL_MAX = 64
# Handoff only. The drain default outlives a 55-minute turn; the rest pace the drain monitor.
_DRAIN_TIMEOUT_SECS = 3600.0
_DRAIN_POLL_SECS = 1.0
_STATUS_TIMEOUT_SECS = 2.0
# A real host answers every frame, an unknown type with ``error``. Only a host that never answered
# any status probe is taken for one that cannot report its open work, and only after this many.
_STATUS_SILENT_PROBES = 3
_READER_DRAIN_SECS = 2.0
# Host frames whose ``request_id`` resolves a pending/late control waiter.
_CONTROL_REPLY_TYPES = frozenset({
    "control.ack", "control.error", "respond.ack", "respond.error", "interrupt.ack",
    "reload_mcp.ack", "shutdown.ack", "status.ack"})


class TurnDispatchRefused(RuntimeError):
    """No turn bytes reached the child; the caller may release its admission claim."""


def append_log_record(path: str | Path, record: str) -> None:
    """Append one log record using O_APPEND and exactly one os.write call."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    text = record if record.endswith("\n") else f"{record}\n"
    if os.name == "nt":
        # CRT O_APPEND is seek+write, not an atomic append across handles.
        # FILE_APPEND_DATA without FILE_WRITE_DATA makes the kernel append.
        import win32con
        import win32file
        from ntsecuritycon import FILE_APPEND_DATA
        handle = win32file.CreateFile(
            str(path), FILE_APPEND_DATA,
            win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE,
            None, win32con.OPEN_ALWAYS, win32con.FILE_ATTRIBUTE_NORMAL, None,
        )
        try:
            win32file.WriteFile(handle, text.encode("utf-8", errors="replace"))
        finally:
            handle.Close()
        return
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, text.encode("utf-8", errors="replace"))
    finally:
        os.close(fd)


def _repo_root() -> Path:
    return Path(project_root_str())


def _check_output(argv: list[str], **kwargs: Any) -> str:
    """Stripped stdout of a short subprocess, or ``""`` on any failure."""
    with contextlib.suppress(Exception):
        return subprocess.check_output(
            argv, stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", stderr=subprocess.DEVNULL,
            timeout=2, **kwargs).strip()
    return ""


def _build_sha() -> str:
    """HEAD sha or ``"unknown"``; shared with ``compute_host`` so the hello handshake agrees."""
    if not inspect_git(cwd=_repo_root()).usable:
        return "unknown"
    return _check_output(["git", "rev-parse", "HEAD"], cwd=str(_repo_root())) or "unknown"


def _call_logged(cb: Callable[[dict], Any], frame: dict, failure: str) -> Any:
    """Invoke a host-frame callback; a raising callback is logged, never propagated."""
    try:
        return cb(frame)
    except Exception:
        logger.exception(failure)
        return None


def _pid_alive(pid: int) -> bool:
    return pid > 0 and pid_exists_stdlib(pid)


def _signal_pid(pid: int, sig: int, label: str) -> bool:
    """Send ``sig``; False when the pid is gone or the signal failed (logged)."""
    try:
        os.kill(pid, sig)
        return True
    except ProcessLookupError:
        return False
    except Exception:
        logger.debug("failed to %s compute host pid=%s", label, pid, exc_info=True)
        return False


def _pid_command(pid: int) -> str:
    if pid <= 0:
        return ""
    with contextlib.suppress(Exception):  # Linux fast path
        data = (Path("/proc") / str(pid) / "cmdline").read_bytes()
        if data:
            return data.replace(b"\x00", b" ").decode("utf-8", errors="replace")
    return _check_output(["ps", "-p", str(pid), "-o", "command="])


def is_compute_host_identity(pid: int) -> bool:
    return "tui_gateway.compute_host" in _pid_command(pid)


@dataclass(eq=False)
class _HostGeneration:
    """One compute-host child and everything it still owes the gateway.

    ``state`` is ``active`` (new turns land here), ``draining`` (superseded, finishing what it owns)
    or ``closed``; a handoff candidate is ``starting`` until it is promoted. Fields are guarded by
    the supervisor's ``_lock``."""

    gen_id: str = "g1"
    registry_path: Path = Path()
    argv: list[str] = field(default_factory=list)
    cwd: Path = Path()
    # The tree the child imports Hermes from; a respawn must not fall back to this process' own.
    code_root: Path = field(default_factory=_repo_root)
    env: dict[str, str] | None = None
    expected_build_sha: str = "unknown"
    state: str = "active"
    proc: subprocess.Popen[str] | None = None
    reader: threading.Thread | None = None
    hello_event: threading.Event = field(default_factory=threading.Event)
    hello: dict[str, Any] = field(default_factory=dict)
    stopped_respawning: bool = False
    respawn_pending: bool = False
    restart_times: list[float] = field(default_factory=list)
    pending_turns: dict[str, tuple[str, Callable[[dict], Any] | None]] = field(default_factory=dict)
    pending_controls: dict[str, queue.Queue[dict]] = field(default_factory=dict)
    # request_id -> (registered_at, handler) for control waiters that timed out while their
    # host work still runs, so the eventual control.ack is not silently dropped.
    # The host emits its control.ack whenever it finishes; without this the ack matched no queue and was
    # silently dropped. See #97948.
    late_control_handlers: dict[str, tuple[float, Callable[[dict], None]]] = field(default_factory=dict)
    # request_id -> sid for both control maps above.
    control_sids: dict[str, str] = field(default_factory=dict)
    # Server->client request id -> sid: a parked clarify/approval only this child can settle.
    # Written by the reader thread alone and without the lock (see ``_track_open_request``).
    open_requests: dict[str, str] = field(default_factory=dict)
    # Threads still applying a finished turn (``submit_turn``'s ``on_complete`` may return one).
    settling: list[threading.Thread] = field(default_factory=list)
    stderr_tail: list[str] = field(default_factory=list)
    # The host's own answer to a ``status`` probe: ``open_work`` means nothing until it is known.
    open_work: bool = False
    open_work_known: bool = False
    status_unsupported: bool = False
    silent_probes: int = 0
    active_sids: frozenset[str] = frozenset()
    drain_deadline: float | None = None
    drain_timer: threading.Timer | None = None
    exit_message: str = ""
    wake: threading.Event = field(default_factory=threading.Event)
    # Writes to a superseded child take this instead of the supervisor lock: a wedged one with a
    # full pipe must not block the generation that is serving.
    write_lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def boot_id(self) -> str:
        return str(self.hello.get("boot_id") or "")

    @property
    def pid(self) -> int:
        return int(self.proc.pid or 0) if self.proc is not None else 0

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None and not self.stopped_respawning

    def sids(self) -> set[str]:
        """Sessions this child still holds work for."""
        return {sid for sid in (*(s for s, _cb in self.pending_turns.values()), *self.control_sids.values(),
                                *tuple(self.open_requests.values()), *self.active_sids) if sid}

    def quiescent(self) -> bool:
        """No turn, control or completion is outstanding on the gateway's side."""
        return not (self.pending_turns or self.pending_controls or self.late_control_handlers
                    or any(thread.is_alive() for thread in self.settling))

    def work_finished(self) -> bool:
        """The host's own word where it gives one; otherwise only what crossed the pipe is known."""
        if self.open_work_known:
            return not self.open_work
        return self.status_unsupported and not self.open_requests

    def snapshot(self) -> dict[str, Any]:
        return {"gen_id": self.gen_id, "state": self.state, "pid": self.pid, "boot_id": self.boot_id,
                "build_sha": str(self.hello.get("build_sha") or ""), "registry_path": str(self.registry_path),
                "pending_turns": sorted(self.pending_turns), "pending_controls": sorted(self.pending_controls),
                "late_control_handlers": sorted(self.late_control_handlers),
                "open_work": self.open_work if self.open_work_known else None,
                "open_work_known": self.open_work_known}


def _server_request_id(params: dict[str, Any]) -> str:
    """The server->client request a ``respond`` answers, in either of its two shapes."""
    for part, key in ((params.get("frame"), "id"), (params.get("lock"), "request_id")):
        if isinstance(part, dict) and part.get(key):
            return str(part[key])
    return ""


def _of_active_generation(name: str) -> Any:
    """Supervisor attribute stored on whichever generation is active."""
    return property(lambda self: getattr(self._active_gen, name),
                    lambda self, value: setattr(self._active_gen, name, value))


class HostSupervisor:
    """Own the persistent compute-host child and relay its frames.

    One generation is active; ``handoff_generation`` adds draining ones. The attributes below read
    the active generation, so code that never hands off sees a single child."""

    _active_gen: _HostGeneration
    _draining_gens: dict[str, _HostGeneration]
    registry_path = _of_active_generation("registry_path")
    argv = _of_active_generation("argv")
    cwd = _of_active_generation("cwd")
    env = _of_active_generation("env")
    expected_build_sha = _of_active_generation("expected_build_sha")
    _proc = _of_active_generation("proc")
    _hello = _of_active_generation("hello")
    _hello_event = _of_active_generation("hello_event")
    _stopped_respawning = _of_active_generation("stopped_respawning")
    _respawn_pending = _of_active_generation("respawn_pending")
    _restart_times = _of_active_generation("restart_times")
    _pending_turns = _of_active_generation("pending_turns")
    _pending_controls = _of_active_generation("pending_controls")
    _late_control_handlers = _of_active_generation("late_control_handlers")
    _stderr_tail = _of_active_generation("stderr_tail")

    def __new__(cls, *_args: Any, **_kwargs: Any) -> HostSupervisor:
        """The generation slots the attributes above live in exist before ``__init__`` fills them."""
        self = super().__new__(cls)
        self._active_gen = _HostGeneration()
        self._draining_gens = {}
        return self

    def __init__(
        self, *, registry_path: str | Path | None = None, argv: list[str] | None = None,
        cwd: str | Path | None = None, env: dict[str, str] | None = None,
        rpc_sink: Callable[[dict], None] | None = None, respawn_max: int = 3,
        heartbeat_secs: int = 15, expected_build_sha: str | None = None,
        expected_hermes_home: str | None = None, autostart: bool = True) -> None:
        self.registry_path = (
            Path(registry_path) if registry_path is not None
            else get_hermes_home() / "state" / _REGISTRY_NAME)
        self.argv = argv or [sys.executable, "-m", "tui_gateway.compute_host"]
        self.cwd = Path(cwd) if cwd is not None else _repo_root()
        self.env = env
        self.rpc_sink = rpc_sink or (lambda _obj: None)
        self.respawn_max = max(0, int(respawn_max))
        self.heartbeat_secs = max(1, int(heartbeat_secs))
        self.expected_build_sha = _build_sha() if expected_build_sha is None else expected_build_sha
        self.expected_hermes_home = (
            str(get_hermes_home()) if expected_hermes_home is None else expected_hermes_home)
        self._lock = threading.RLock()
        self._closing = False
        self._last_progress_counter = 0
        # Generation registries are named after the first one's path, however many handoffs follow.
        self._registry_base = self.registry_path
        self._generation_count = 1
        self._candidate_gen: _HostGeneration | None = None
        self._session_gen: dict[str, str] = {}  # sid -> gen_id of the child holding its work
        self._handoff_lock = threading.Lock()
        if autostart:
            self.start()

    @property
    def boot_id(self) -> str:
        """Current child's identity, including when a late control ack is adopted."""
        return self._active_gen.boot_id

    def known_boot_ids(self) -> frozenset[str]:
        """Boot ids of every child whose frames are current: the active one and all still draining.

        Takes no lock: the bridge asks while it holds a session's ``history_lock``, which
        ``reconcile_turn`` acquires with ``_lock`` held. ``_promote`` files a child as draining before
        it replaces it, so a boot id never drops out in between."""
        gens = (self._active_gen, *list(self._draining_gens.values()))
        return frozenset(gen.boot_id for gen in gens if gen.boot_id)

    def generations(self) -> list[dict[str, Any]]:
        """What each live generation is and still owes, active first (drills and diagnostics)."""
        with self._lock:
            return [gen.snapshot() for gen in self._generations_locked()]

    def _generations_locked(self) -> tuple[_HostGeneration, ...]:
        return (self._active_gen, *self._draining_gens.values())

    @property
    def pid(self) -> int:
        return self._active_gen.pid

    def is_running(self) -> bool:
        return self._active_gen.is_running()

    @property
    def closing(self) -> bool:
        return self._closing

    @property
    def stopped_respawning(self) -> bool:
        return self._stopped_respawning

    @property
    def respawn_pending(self) -> bool:
        return self._respawn_pending

    def start(self) -> None:
        with self._lock:
            if self.is_running():
                return
            self._closing = False
            self.reconcile_startup_orphan()
            self._spawn_locked(reason="startup")

    def shutdown(self) -> None:
        with self._lock:
            self._closing = True
            self._respawn_pending = False
            active, candidate = self._active_gen, self._candidate_gen
            draining = list(self._draining_gens.values())
            for gen in draining:
                self._forget_draining_locked(gen)
                gen.state = "closed"
                gen.wake.set()
        # Side by side: one wedged child must not spend the others' share of the stop budget.
        # health: allow HX012 -- one supervisor serves every profile; stopping a child reads no profile state
        others = [(gen, threading.Thread(target=self._stop_generation, args=(gen,), daemon=True,
                                         name=f"compute-host-stop-{gen.gen_id}")) for gen in draining]
        for _gen, thread in others:
            thread.start()
        if candidate is not None and candidate.proc is not None:
            self._terminate_process(candidate.proc)
        self._stop_generation(active)
        for gen, thread in others:
            thread.join(_SHUTDOWN_TIMEOUT_SECS)
            if thread.is_alive() and gen.proc is not None:  # stuck writing to a child that stopped reading
                self._terminate_process(gen.proc)

    def _stop_generation(self, gen: _HostGeneration) -> None:
        """Close one child cleanly, or terminate it; its registry goes either way."""
        proc = gen.proc
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                self._send_to(gen, {"type": "shutdown", "request_id": f"shutdown-{uuid.uuid4().hex}"})
                proc.wait(timeout=_SHUTDOWN_TIMEOUT_SECS)
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):  # gone, closed pipe, or too slow
            self._terminate_process(proc)
        finally:
            self._remove_registry(gen)

    # ── handoff ──────────────────────────────────────────────────────────────

    def handoff_generation(
        self, *, argv: list[str] | None = None, expected_build_sha: str | None = None,
        drain_timeout_s: float = _DRAIN_TIMEOUT_SECS, cwd: str | Path | None = None,
        env: dict[str, str] | None = None) -> dict[str, Any]:
        """Boot a new child, move new turns to it and let the current one finish what it owns.

        ``argv``/``cwd``/``env`` default to the current child's; a new release passes its own ``cwd``
        so the child imports that tree. The current child is untouched until the new one has said
        hello and passed validation, so a failed boot raises and changes nothing."""
        with self._handoff_lock:
            green = self._new_candidate(argv, expected_build_sha, cwd, env)
            try:
                self._spawn_child(green, reason="handoff")
                self._probe_open_work(self._active_gen)
                blue = self._promote(green, drain_timeout_s)
            except BaseException:
                if green.proc is not None:
                    self._terminate_process(green.proc)
                self._remove_registry(green)
                raise
            finally:
                with self._lock:
                    self._candidate_gen = None
        logger.info("compute host handoff %s -> %s (pid %s -> %s); %s turn(s) draining",
                    blue.gen_id, green.gen_id, blue.pid, green.pid, len(blue.pending_turns))
        with self._lock:
            return {**green.snapshot(), "previous": blue.snapshot(), "drain_timeout_s": float(drain_timeout_s)}

    def _new_candidate(self, argv: list[str] | None, expected_build_sha: str | None, cwd: str | Path | None,
                       env: dict[str, str] | None) -> _HostGeneration:
        with self._lock:
            if self._closing:
                raise RuntimeError("compute host supervisor is shutting down")
            blue = self._active_gen
            self._generation_count += 1
            gen_id = f"g{self._generation_count}-{uuid.uuid4().hex[:8]}"
            base = self._registry_base
            self._candidate_gen = green = _HostGeneration(
                gen_id=gen_id, state="starting", registry_path=base.with_name(f"{base.stem}.{gen_id}{base.suffix}"),
                argv=list(argv) if argv else list(blue.argv), cwd=Path(cwd) if cwd is not None else blue.cwd,
                code_root=Path(cwd) if cwd is not None else blue.code_root,
                env=env if env is not None else blue.env,
                # The current child's sha describes the build being replaced, never the new one.
                expected_build_sha=expected_build_sha or "unknown")
        # A gateway killed after a handoff leaves generation registries nothing else would read.
        for path in base.parent.glob(f"{base.stem}.g*{base.suffix}"):
            with contextlib.suppress(OSError, ValueError, AttributeError):
                if not _pid_alive(int(json.loads(path.read_text(encoding="utf-8-sig")).get("host_pid") or 0)):
                    path.unlink(missing_ok=True)
        return green

    def _promote(self, green: _HostGeneration, drain_timeout_s: float) -> _HostGeneration:
        with self._lock:
            if self._closing:
                raise RuntimeError("compute host supervisor is shutting down")
            if green.proc is None or green.proc.poll() is not None:
                raise RuntimeError(f"compute host exited before handoff; stderr={green.stderr_tail[-5:]}")
            blue, green.state = self._active_gen, "active"
            blue.respawn_pending = False
            if blue.proc is None:  # never started, or its crash has already settled what it owed
                blue.state = "closed"
                self._active_gen = green
                return blue
            blue.state = "draining"
            self._draining_gens[blue.gen_id] = blue  # before the swap: see ``known_boot_ids``
            self._active_gen = green
            self._session_gen.update(dict.fromkeys(blue.sids(), blue.gen_id))
            # A timer, not a check in the monitor: a monitor stuck writing to a wedged child would
            # never reach the check, and terminating the child is what frees it.
            timeout = max(0.0, float(drain_timeout_s))
            blue.drain_deadline = time.monotonic() + timeout
            blue.drain_timer = threading.Timer(timeout, self._expire_draining_gen, args=(blue,))
            blue.drain_timer.daemon = True
            blue.drain_timer.start()
            # health: allow HX012 -- like the reader threads: callbacks bind their own session's scope
            threading.Thread(target=self._drain_loop, args=(blue,), name=f"compute-host-drain-{blue.gen_id}",
                             daemon=True).start()
        return blue

    def _owner_locked(self, sid: str, server_request_id: str = "") -> _HostGeneration:
        """The child a frame for ``sid`` belongs to: the draining one that still holds its work, else
        the active one. An open server->client request pins its answer to the child that asked."""
        if server_request_id:
            for gen in self._generations_locked():
                if server_request_id in gen.open_requests:
                    return gen
        gen = self._draining_gens.get(self._session_gen.get(sid, ""))
        if gen is not None and gen.state == "draining" and sid in gen.sids():
            return gen
        return self._active_gen

    def _unpin_locked(self, gen: _HostGeneration, sid: str) -> None:
        if self._session_gen.get(sid) == gen.gen_id and sid not in gen.sids():
            self._session_gen.pop(sid, None)

    def _drain_loop(self, gen: _HostGeneration) -> None:
        """Retire ``gen`` once it owes nothing (background work ends without a frame, hence the poll)."""
        settled = False
        while gen.state == "draining" and not self._closing and not self._maybe_retire_draining_gen(
                gen, refresh=settled):
            settled = gen.wake.wait(_DRAIN_POLL_SECS)
            gen.wake.clear()

    def _maybe_retire_draining_gen(self, gen: _HostGeneration, *, refresh: bool = False) -> bool:
        """Close a draining child that owes nothing on either side of the pipe. True once it is gone.
        ``refresh`` re-reads which sessions it still holds even while others are busy.

        The probe's answer comes back through the child's own frame reader, so every frame it sent
        before that (a late ack's handler included) has been handled by the time it is read."""
        with self._lock:
            dropped = self._drop_late_handlers_locked(gen, expired_only=True)
            waiting, dead = not gen.quiescent(), gen.proc is None or gen.proc.poll() is not None
        self._fire_dropped_late_handlers(dropped)
        if dead:
            self._lose_draining_gen(gen, gen.exit_message or "compute host exited while draining")
            return True
        if waiting and not refresh:
            return False
        self._probe_open_work(gen)
        with self._lock:
            if gen.state != "draining":
                return True
            if not gen.quiescent() or not gen.work_finished():
                return False
            gen.state = "closed"  # nothing routes here any more
        # Stays in ``_draining_gens`` while it exits: an ack it already delivered may still be on its
        # way into the session, and must not be taken for a stale child's.
        self._stop_generation(gen)
        with self._lock:
            self._forget_draining_locked(gen)
        logger.info("compute host generation %s drained and closed", gen.gen_id)
        return True

    def _probe_open_work(self, gen: _HostGeneration) -> None:
        """Ask the child what it still holds, and record the answer on ``gen``."""
        request_id = f"status-{uuid.uuid4().hex}"
        ack: dict[str, Any] = {}
        try:
            ack = self._await_reply(
                {"type": "status", "request_id": request_id}, request_id, _STATUS_TIMEOUT_SECS, gen=gen)
        except (TurnDispatchRefused, OSError, ValueError):
            return  # not running: its exit is what settles it
        except queue.Empty:
            pass
        with self._lock:
            gen.status_unsupported = gen.status_unsupported or ack.get("type") == "error"
            if "open_work" in ack:
                gen.open_work, gen.open_work_known = ack["open_work"] is not False, True
                gen.active_sids = frozenset(str(sid) for sid in ack.get("active_sids") or ())
                for sid in [s for s, owner in self._session_gen.items() if owner == gen.gen_id]:
                    self._unpin_locked(gen, sid)
                if gen.state == "draining":  # a session that has since started elsewhere stays there
                    for sid in gen.active_sids:
                        self._session_gen.setdefault(sid, gen.gen_id)
            elif gen.open_work_known:
                gen.open_work = True  # it reports, but not now: the last answer is no longer evidence
            elif not ack:
                gen.silent_probes += 1
                gen.status_unsupported = gen.status_unsupported or gen.silent_probes >= _STATUS_SILENT_PROBES

    def _expire_draining_gen(self, gen: _HostGeneration) -> None:
        if gen.state != "draining" or self._closing:
            return
        logger.warning("compute host generation %s still busy at its drain deadline: turns=%s controls=%s late=%s "
                       "open_work=%s; terminating pid=%s", gen.gen_id, len(gen.pending_turns), len(gen.pending_controls),
                       len(gen.late_control_handlers), gen.open_work if gen.open_work_known else "unknown", gen.pid)
        gen.exit_message = "compute host stopped at its drain deadline"
        if gen.proc is not None:
            self._terminate_process(gen.proc)
        self._lose_draining_gen(gen, gen.exit_message)

    def _lose_draining_gen(self, gen: _HostGeneration, message: str) -> None:
        """A draining child is dead: settle what it owed, and only that. Idempotent."""
        if gen.reader is not None and gen.reader is not threading.current_thread():
            gen.reader.join(_READER_DRAIN_SECS)  # a turn.end it wrote before dying still counts
        with self._lock:
            if gen.state != "draining":
                return
            gen.state = "closed"
            gen.proc = None
        self._remove_registry(gen)
        self._fail_pending_turns(reason="crash", message=message, gen=gen)
        with self._lock:
            self._forget_draining_locked(gen)

    def _forget_draining_locked(self, gen: _HostGeneration) -> None:
        if gen.drain_timer is not None:
            gen.drain_timer.cancel()
        self._draining_gens.pop(gen.gen_id, None)
        for sid in [s for s, owner in self._session_gen.items() if owner == gen.gen_id]:
            self._session_gen.pop(sid, None)

    def reconcile_startup_orphan(self) -> str:
        """Terminate a stale registered host, guarding against PID reuse."""
        try:
            data = json.loads(self.registry_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return "none"
        except Exception:
            data = None
        try:
            pid = int((data or {}).get("host_pid") or 0)
        except Exception:
            pid = 0
        if data is None:
            outcome = "invalid-registry"
        elif pid <= 0 or not _pid_alive(pid):
            outcome = "not-running"
        elif not self._pid_matches_compute_host(pid):
            outcome = "pid-reuse-ignored"  # PID reused by another process: never signal it
        else:
            self._terminate_pid(pid, timeout=_SHUTDOWN_TIMEOUT_SECS)
            outcome = "terminated"
        self._remove_registry()
        return outcome

    def _start_unless_draining(self, sid: str, server_request_id: str = "") -> None:
        """``start()`` for a frame the active child will take; a draining owner is already up."""
        with self._lock:
            owner_is_active = self._owner_locked(sid, server_request_id) is self._active_gen
        if owner_is_active:
            self.start()

    def submit_turn(self, frame: dict[str, Any], *, on_complete: Callable[[dict], Any] | None = None) -> str:
        """Dispatch one turn. ``on_complete`` gets its terminal frame on the reader thread; it may
        return the ``Thread`` that finishes the work, and a draining child outlives that thread.

        A session a draining child still works for stays there, where the child's own busy check
        answers a second prompt; every other session goes to the active child."""
        sid = str(frame.get("sid") or "")
        try:
            self._start_unless_draining(sid)
        except Exception as exc:
            raise TurnDispatchRefused(str(exc)) from exc
        request_id = str(frame.get("request_id") or uuid.uuid4().hex)
        payload = {**frame, "type": "turn.start", "request_id": request_id}
        with self._lock:
            gen = self._owner_locked(sid)
            gen.pending_turns[request_id] = (sid, on_complete)
            if sid:
                self._session_gen[sid] = gen.gen_id
        try:
            self._send_to(gen, payload)
        except TurnDispatchRefused:
            with self._lock:
                gen.pending_turns.pop(request_id, None)
                self._unpin_locked(gen, sid)
            gen.wake.set()
            raise
        except Exception:
            # A failed write/flush may have delivered the complete frame. Keep the
            # settlement callback and settle only on a correlated end or confirmed death.
            timer = threading.Timer(_UNCERTAIN_SEND_SETTLE_SECS, self.reconcile_turn, args=(request_id,))
            timer.daemon = True
            timer.start()
            raise
        return request_id

    def reconcile_turn(self, request_id: str) -> bool:
        """Bound an ambiguous send by stopping its host; never infer death from a timeout."""
        with self._lock:
            gen = next((g for g in self._generations_locked() if request_id in g.pending_turns), None)
            if gen is None:
                return True
            proc = gen.proc
        if proc is not None:
            self._terminate_process(proc)
            if proc.poll() is None:
                return False
        with self._lock:
            if request_id not in gen.pending_turns:
                return True
            if gen.proc is not proc:
                return False
            gen.proc = None
            self._fail_pending_turns(
                reason="crash", message="compute host stopped after uncertain dispatch", gen=gen)
        gen.wake.set()
        return True

    def interrupt(self, sid: str, *, request_id: str | None = None) -> None:
        self._start_unless_draining(sid)
        with self._lock:
            gen = self._owner_locked(sid)
        self._send_to(
            gen, {"type": "interrupt", "sid": sid, "request_id": request_id or uuid.uuid4().hex})

    def has_pending_turn(self, sid: str) -> bool:
        """True when a host completion callback is still registered for ``sid``.

        Read by the serving process to tell "the host still owes this session a
        terminal frame" from "nothing will ever call back for it". Entries are
        added in :meth:`submit_turn` and removed by ``turn.end``/``turn.error``
        handling or :meth:`_fail_pending_turns`, all under ``self._lock``.
        """
        with self._lock:
            return any(s == sid for gen in self._generations_locked() for s, _cb in gen.pending_turns.values())

    def _await_reply(self, frame: dict[str, Any], request_id: str, timeout: float,
                     on_late_ack: Callable[[dict], None] | None = None, *,
                     gen: _HostGeneration | None = None, server_request_id: str = "") -> dict:
        """Send ``frame`` and block for the host reply carrying ``request_id``. On timeout ``on_late_ack``
        takes over in the same locked step that retires the waiter's queue, so a reply landing at any moment
        reaches exactly one of them (a dropped ack would leak whatever the handler releases)."""
        q: queue.Queue[dict] = queue.Queue(maxsize=1)
        sid = str(frame.get("sid") or "")
        with self._lock:
            if gen is None:
                gen = self._owner_locked(sid, server_request_id)
            gen.pending_controls[request_id] = q
            gen.control_sids[request_id] = sid
        try:
            self._send_to(gen, frame)
            return q.get(timeout=timeout)
        except queue.Empty:
            dropped: list = []
            with self._lock:
                gen.pending_controls.pop(request_id, None)
                if not q.empty():  # landed after the wait gave up, before the queue was retired
                    return q.get_nowait()
                if on_late_ack is not None:
                    dropped = ([(request_id, on_late_ack)] if gen.state == "closed"  # nobody left to answer
                               else self._register_late_control_handler_locked(request_id, on_late_ack, gen))
            self._fire_dropped_late_handlers(dropped)
            raise
        finally:
            with self._lock:
                gen.pending_controls.pop(request_id, None)
                if request_id not in gen.late_control_handlers:
                    self._forget_control_locked(gen, request_id)
            if frame["type"] != "status":  # the drain monitor's own probe must not wake it
                gen.wake.set()

    def respond(self, sid: str, params: dict[str, Any], *, timeout: float = 15.0,
                start_if_missing: bool = True) -> dict:
        """Deliver to the owning host; reconciliation must never resurrect a dead host."""
        answered = _server_request_id(params)
        if start_if_missing:
            self._start_unless_draining(sid, answered)
        else:
            with self._lock:
                running = self._owner_locked(sid, answered).is_running()
            if not running:
                raise RuntimeError("Compute request owner unavailable")
        request_id = uuid.uuid4().hex
        frame = {"type": "respond", "sid": sid, "request_id": request_id, "params": dict(params)}
        return self._await_reply(frame, request_id, timeout, server_request_id=answered)

    def reload_mcp(self, sid: str, *, request_id: str | None = None) -> dict:
        payload = {"type": "reload_mcp", "sid": sid, "request_id": request_id or uuid.uuid4().hex}
        return self.control(sid, route_name="reload.mcp", wait=True, payload=payload)

    def control(
        self, sid: str, *, route_name: str, payload: dict[str, Any] | None = None,
        wait: bool = True, timeout: float = 30.0, on_late_ack: Callable[[dict], None] | None = None,
    ) -> dict:
        """Send a control frame; with ``wait`` block up to ``timeout`` for its ack. ``on_late_ack``
        (only with ``wait``) keeps the request adoptable after the waiter gives up: the host's
        eventual ``control.ack``/``control.error``/``error`` fires it once (bounded by
        ``_LATE_CONTROL_TTL_SECS``/``_MAX``) instead of being dropped."""
        if route_name not in MUTATOR_ROUTE_TABLE:
            raise ValueError(f"unclassified host mutator route: {route_name}")
        self._start_unless_draining(sid)
        payload = payload or {}
        request_id = str(payload.get("request_id") or uuid.uuid4().hex)
        frame = {"type": "control", **payload, "sid": sid, "route_name": route_name,
                 "request_id": request_id}
        if not wait:
            with self._lock:
                gen = self._owner_locked(sid)
            self._send_to(gen, frame)
            return {"status": "sent", "request_id": request_id}
        return self._await_reply(frame, request_id, timeout, on_late_ack)

    def _register_late_control_handler(self, request_id: str, handler: Callable[[dict], None]) -> None:
        with self._lock:
            dropped = self._register_late_control_handler_locked(request_id, handler)
        self._fire_dropped_late_handlers(dropped)

    def _register_late_control_handler_locked(self, request_id: str, handler: Callable[[dict], None],
                                              gen: _HostGeneration | None = None) -> list:
        """Register under ``self._lock``; returns the handlers the TTL or the cap dropped, for the caller to fire
        outside the lock (``_fire_dropped_late_handlers``)."""
        gen = gen or self._active_gen
        dropped = self._drop_late_handlers_locked(gen)
        gen.late_control_handlers[request_id] = (time.monotonic(), handler)
        return dropped

    def _drop_late_handlers_locked(self, gen: _HostGeneration, *, expired_only: bool = False) -> list:
        """Take out the handlers past the TTL and, unless ``expired_only``, the oldest over the cap."""
        now = time.monotonic()
        dropped = []
        handlers = gen.late_control_handlers
        for rid in [r for r, (at, _cb) in handlers.items() if now - at > _LATE_CONTROL_TTL_SECS]:
            dropped.append((rid, handlers.pop(rid)[1]))
        while not expired_only and len(handlers) >= _LATE_CONTROL_MAX:
            rid = min(handlers, key=lambda r: handlers[r][0])
            dropped.append((rid, handlers.pop(rid)[1]))
        for rid, _cb in dropped:
            self._forget_control_locked(gen, rid)
        return dropped

    def _forget_control_locked(self, gen: _HostGeneration, request_id: str) -> None:
        """A control on ``gen`` is settled: drop its session record."""
        self._unpin_locked(gen, gen.control_sids.pop(request_id, ""))

    @staticmethod
    def _fire_dropped_late_handlers(dropped: list) -> None:
        """A dropped handler still fires once, with a ``control.error``: it may own a release (a transcript
        claim) that nothing else would run."""
        for rid, cb in dropped:
            frame = {"type": "control.error", "request_id": rid,
                     "message": "compute host reply abandoned: no answer within the late-ack window"}
            _call_logged(cb, frame, f"compute host late control drop handler failed (request_id={rid})")

    def _deliver_control_frame(
        self, request_id: str, frame: dict[str, Any], gen: _HostGeneration | None = None) -> None:
        gen = gen or self._active_gen
        with self._lock:
            q = gen.pending_controls.get(request_id)
            if q is not None:
                # _await_reply must not retire the queue between lookup and delivery.
                with contextlib.suppress(queue.Full):
                    q.put_nowait(frame)
                return
            late = gen.late_control_handlers.pop(request_id, None)
        if late is not None:
            _call_logged(late[1], frame, f"compute host late control ack handler failed (request_id={request_id})")
            with self._lock:  # only now: the handler may be adopting state this child published
                self._forget_control_locked(gen, request_id)
            gen.wake.set()

    def _spawn_locked(self, *, reason: str) -> None:
        self._spawn_child(self._active_gen, reason=reason)

    def _spawn_child(self, gen: _HostGeneration, *, reason: str) -> None:
        """Start ``gen``'s process and wait for its hello. The active generation spawns under
        ``_lock``; a handoff candidate must not, or its boot would freeze the child still serving."""
        if gen.stopped_respawning:
            raise RuntimeError("compute host respawn disabled after crash loop")
        gen.hello_event.clear()
        gen.hello = {}
        env = {**hermes_subprocess_env(inherit_credentials=True), **os.environ, **(gen.env or {})}
        env["HERMES_COMPUTE_HOST_HEARTBEAT_SECS"] = str(self.heartbeat_secs)
        root = str(gen.code_root)
        env.setdefault("PYTHONPATH", root)
        if root not in env["PYTHONPATH"].split(os.pathsep):
            env["PYTHONPATH"] = root + os.pathsep + env["PYTHONPATH"]
        # Lossy UTF-8 decode: a locale-mismatched byte must not raise inside the drain threads.
        proc = subprocess.Popen(
            gen.argv, cwd=str(gen.cwd), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1,
            # detached-spawn: ok — compute host exits on its own parent-guard (compute_host._parent_guard_loop) and flushes sessions; a supervisor KILL could cut that flush short
            start_new_session=True)
        gen.proc = proc
        threads = [threading.Thread(target=target, args=(proc, gen), name=name, daemon=True)
                   for target, name in ((self._drain_stdout, "compute-host-stdout"),
                                        (self._drain_stderr, "compute-host-stderr"),
                                        (self._wait_for_exit, "compute-host-wait"))]
        gen.reader = threads[0]
        for thread in threads:
            thread.start()
        if not gen.hello_event.wait(timeout=_HELLO_TIMEOUT_SECS) or not gen.hello:
            self._terminate_process(proc)
            raise RuntimeError(f"compute host did not send hello; stderr={gen.stderr_tail[-5:]}")
        self._validate_hello(gen)
        self._persist_registry(gen)
        logger.info("compute host started pid=%s reason=%s", proc.pid, reason)

    def _validate_hello(self, gen: _HostGeneration | None = None) -> None:
        gen = gen or self._active_gen
        hello = gen.hello
        if not hello:
            raise RuntimeError("compute host missing hello")
        got_home = str(hello.get("hermes_home") or "")
        if got_home and got_home != self.expected_hermes_home:
            raise RuntimeError(
                f"compute host HERMES_HOME mismatch: {got_home} != {self.expected_hermes_home}")
        got_sha = str(hello.get("build_sha") or "")
        expected = gen.expected_build_sha
        if expected != "unknown" and got_sha not in {"", "unknown", expected}:
            raise RuntimeError(f"compute host build mismatch: {got_sha} != {expected}")

    def _persist_registry(self, gen: _HostGeneration) -> None:
        gen.registry_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = gen.registry_path.with_suffix(gen.registry_path.suffix + ".tmp")
        payload = {"host_pid": gen.pid, "boot_id": gen.hello.get("boot_id") or "",
                   "build_sha": gen.hello.get("build_sha") or "", "started_at": time.time(),
                   "argv": gen.argv}
        tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        tmp.replace(gen.registry_path)

    def _remove_registry(self, gen: _HostGeneration | None = None) -> None:
        try:
            (gen or self._active_gen).registry_path.unlink(missing_ok=True)
        except Exception:
            logger.debug("failed to remove compute host registry", exc_info=True)

    def _send_to(self, gen: _HostGeneration, frame: dict[str, Any]) -> None:
        """Send to the generation the caller resolved, even when a handoff lands in between."""
        with self._lock:
            if gen is self._active_gen:
                self._send_frame(frame)
                return
        encoded = self._encode_frame(frame)
        with gen.write_lock:
            self._write_to(gen, encoded)

    def _send_frame(self, frame: dict[str, Any]) -> None:
        encoded = self._encode_frame(frame)
        with self._lock:
            self._write_to(self._active_gen, encoded)

    @staticmethod
    def _encode_frame(frame: dict[str, Any]) -> str:
        try:
            return json.dumps(frame, separators=(",", ":"), ensure_ascii=False) + "\n"
        except (TypeError, ValueError) as exc:
            raise TurnDispatchRefused(str(exc)) from exc

    @staticmethod
    def _write_to(gen: _HostGeneration, encoded: str) -> None:
        proc = gen.proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            raise TurnDispatchRefused("compute host is not running")
        proc.stdin.write(encoded)
        proc.stdin.flush()

    def _drain_stdout(self, proc: subprocess.Popen[str], gen: _HostGeneration | None = None) -> None:
        gen = gen or self._active_gen
        assert proc.stdout is not None
        for raw in proc.stdout:
            try:
                frame = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning("compute host emitted invalid json: %r", raw[:200])
                continue
            if isinstance(frame, dict):
                # A dead process's pipe may still drain after its replacement is
                # live. Never let that reader publish into the new incarnation.
                # ``proc is None`` (exit observed, no replacement yet) is not a
                # replacement: frames the child wrote before dying still deliver.
                current = gen.proc
                if (current is not None and current is not proc) or gen.state == "closed":
                    continue
                self._handle_host_frame(frame, gen)

    def _drain_stderr(self, proc: subprocess.Popen[str], gen: _HostGeneration | None = None) -> None:
        gen = gen or self._active_gen
        assert proc.stderr is not None
        for raw in proc.stderr:
            if text := raw.rstrip("\n"):
                gen.stderr_tail = (gen.stderr_tail + [text])[-80:]
                logger.warning("compute host stderr: %s", text)

    def _handle_host_frame(self, frame: dict[str, Any], gen: _HostGeneration | None = None) -> None:
        gen = gen or self._active_gen
        ftype = str(frame.get("type") or "")
        request_id = str(frame.get("request_id") or "")
        if ftype in _CONTROL_REPLY_TYPES or (ftype == "error" and request_id):
            self._deliver_control_frame(request_id, frame, gen)
        elif ftype == "hello":
            gen.hello = dict(frame)
            gen.hello_event.set()
        elif ftype == "hb":
            self._last_progress_counter = int(frame.get("progress_counter") or self._last_progress_counter)
            logger.debug("compute host heartbeat: %s", frame)
        elif ftype == "rpc":
            if isinstance(frame.get("message"), dict):
                self._track_open_request(gen, frame["message"])
                _call_logged(self.rpc_sink, frame["message"], "compute host RPC sink failed")
        elif ftype in ("turn.end", "turn.error"):
            self._finish_turn(gen, request_id, frame)

    def _finish_turn(self, gen: _HostGeneration, request_id: str, frame: dict[str, Any]) -> None:
        with self._lock:
            pending = gen.pending_turns.pop(request_id, None)
        if pending is None:
            return
        worker = None if pending[1] is None else _call_logged(
            pending[1], frame, "compute host turn completion callback failed")
        with self._lock:
            gen.settling = [thread for thread in gen.settling if thread.is_alive()]
            if isinstance(worker, threading.Thread):
                gen.settling.append(worker)
            # The last status report predates this turn's end; the next one says if work remains.
            gen.active_sids -= {pending[0]}
            self._unpin_locked(gen, pending[0])
        gen.wake.set()

    def _track_open_request(self, gen: _HostGeneration, message: dict[str, Any]) -> None:
        """Remember which child asked a server->client request until that child withdraws it (it
        emits ``request.cancel`` for an answered one too).

        Runs for every streamed frame, so it takes no lock: a sender holding ``_lock`` on a full
        stdin pipe is waiting for this very thread to keep reading."""
        raw = message.get("params")
        params: dict[str, Any] = raw if isinstance(raw, dict) else {}
        if isinstance(message.get("id"), str) and message.get("method") not in (None, "event"):
            gen.open_requests[message["id"]] = str(params.get("session_id") or "")
        elif params.get("type") == "request.cancel" and isinstance(params.get("payload"), dict):
            gen.open_requests.pop(str(params["payload"].get("id") or ""), None)

    def _wait_for_exit(self, proc: subprocess.Popen[str], gen: _HostGeneration | None = None) -> None:
        gen = gen or self._active_gen
        code = proc.wait()
        with self._lock:
            if gen.state == "starting":
                gen.hello_event.set()  # do not make the handoff wait out the hello timeout
                return
            if self._closing:
                return
            superseded = gen is not self._active_gen
            if not superseded:
                if gen.proc is not proc:
                    return
                gen.proc = None
                self._remove_registry()
        if superseded:
            self._lose_draining_gen(gen, gen.exit_message or f"compute host exited with code {code}")
            return
        self._fail_pending_turns(reason="crash", message=f"compute host exited with code {code}", gen=gen)
        gen.wake.set()  # a handoff may have superseded it meanwhile
        self._maybe_respawn_after_crash()

    def _fail_pending_turns(self, *, reason: str, message: str, gen: _HostGeneration | None = None) -> None:
        gen = gen or self._active_gen
        with self._lock:
            pending = gen.pending_turns
            gen.pending_turns = {}
            gen.open_requests.clear()
            gen.active_sids = frozenset()
        failure = {"reason": reason, "message": message}
        for request_id, (sid, cb) in pending.items():
            _call_logged(self.rpc_sink, {"jsonrpc": "2.0", "method": "event",
                         "params": {"type": "error", "session_id": sid, "payload": dict(failure)}},
                         "compute host RPC sink failed")
            if cb is not None:
                frame = {"type": "turn.error", "sid": sid, "request_id": request_id, **failure}
                _call_logged(cb, frame, "compute host error callback failed")
        # A crashed host never emits the late acks timed-out control waiters still expect; fail
        # them too so the client's "still running" notice can't hang.
        with self._lock:
            late = gen.late_control_handlers
            gen.late_control_handlers = {}
            # No respawn will ever answer for a superseded child, so its blocked callers hear it now.
            waiting = dict(gen.pending_controls) if gen.state in ("draining", "closed") else {}
        for request_id, (_registered_at, handler) in late.items():
            frame = {"type": "control.error", "request_id": request_id, **failure}
            _call_logged(handler, frame, "compute host late control error handler failed")
        for request_id, q in waiting.items():
            with contextlib.suppress(queue.Full):
                q.put_nowait({"type": "control.error", "request_id": request_id, **failure})
        with self._lock:
            for request_id in late:
                self._forget_control_locked(gen, request_id)
            for sid, _cb in pending.values():
                self._unpin_locked(gen, sid)

    def _maybe_respawn_after_crash(self) -> None:
        with self._lock:
            gen = self._active_gen  # only ever this one: a draining child is not replaced
            if self._closing or gen.stopped_respawning or gen.respawn_pending or gen.proc is not None:
                return
            now = time.monotonic()
            gen.restart_times = [t for t in gen.restart_times if now - t <= _RESPAWN_WINDOW_SECS]
            if len(gen.restart_times) >= self.respawn_max:
                gen.stopped_respawning = True
                logger.error(
                    "compute host crash loop: max %s restarts per 5min reached; not respawning",
                    self.respawn_max)
                return
            gen.restart_times.append(now)
            gen.respawn_pending = True
            # Small bounded backoff; tests and first recovery stay quick.
            delay = min(5.0, 0.25 * (2 ** max(0, len(gen.restart_times) - 1)))

        def _respawn() -> None:
            try:
                time.sleep(delay)
                with self._lock:
                    if (self._closing or gen is not self._active_gen or gen.stopped_respawning
                            or gen.proc is not None):
                        return
                    try:
                        self._spawn_child(gen, reason="crash")
                    except Exception:
                        logger.exception("compute host respawn failed")
            finally:
                with self._lock:
                    gen.respawn_pending = False
        threading.Thread(target=_respawn, name="compute-host-respawn", daemon=True).start()

    _pid_matches_compute_host = staticmethod(is_compute_host_identity)

    def _terminate_pid(self, pid: int, *, timeout: float = _SHUTDOWN_TIMEOUT_SECS) -> None:
        if not _signal_pid(pid, signal.SIGTERM, "SIGTERM"):
            return
        deadline = time.monotonic() + timeout
        while _pid_alive(pid):
            if time.monotonic() >= deadline:
                _signal_pid(pid, signal.SIGKILL, "SIGKILL")
                return
            time.sleep(0.05)

    def _terminate_process(self, proc: subprocess.Popen[str]) -> None:
        if proc.poll() is not None:
            return
        with contextlib.suppress(Exception):
            proc.terminate()
            proc.wait(timeout=_SHUTDOWN_TIMEOUT_SECS)
            return
        for step in (proc.kill, lambda: proc.wait(timeout=2)):
            with contextlib.suppress(Exception):
                step()


__all__ = ["MUTATOR_ROUTE_TABLE", "HostSupervisor", "append_log_record", "is_compute_host_identity"]
