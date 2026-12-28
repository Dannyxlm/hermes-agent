"""Opt-in compute host that outlives the gateway that started it.

``tui_gateway.compute_host`` lives on its parent's stdio and dies with it. The host here listens on
a ``0600`` Unix socket instead: a gateway detaches before it restarts, turns and parked questions
keep running, and the next gateway (one runtime epoch later) attaches, replays what it missed,
adopts the executions in SQLite and retires the host once it holds no work.

Nothing on the live path imports this module. A gateway that wires it in must check
:func:`reattach_enabled` (off unless ``HERMES_COMPUTE_HOST_REATTACH=1``) and must start the host
outside its own service cgroup: systemd's ``KillMode=control-group`` / ``mixed`` stops every process
of a unit, whatever session it is in.

Wire: one JSON object per line. The first frame of a connection must be ``attach``.

====================  =============================================================================
gateway -> host       answer
====================  =============================================================================
``attach``            ``{secret, epoch, last_seq}`` -> ``attach.ack {ok, boot_id, generation_id, pid,
                      epoch, open_work, pending_turns, pending_controls, turn_sids, active_sids,
                      open_requests, replayed_count, replay_gap, last_seq}`` and then every buffered
                      frame with ``seq > last_seq``; or ``attach.error {ok: false, code, message}``
                      and a closed connection (``permission_denied``, ``invalid_attach``,
                      ``stale_epoch``, ``closing``)
``status``            ``status.ack {open_work, pending_turns, pending_controls, turn_sids,
                      active_sids, open_requests, last_seq}``
``detach``            ``{adoption_window_s?}`` -> ``detach.ack {ok, last_seq, adoption_window_s}``, the
                      connection's last frame
``shutdown``          ``shutdown.ack``; turns get a bounded drain, then the host exits 0
``turn.start`` ``respond`` ``interrupt`` ``control`` ``reload_mcp``
                      the ``ComputeHost`` frames, unchanged
====================  =============================================================================

``pending_turns`` / ``pending_controls`` are request ids; ``turn_sids`` maps a turn's request id to
its session. Work frames (``rpc``, ``turn.*``, ``*.ack``) carry a monotonic ``seq``; the answers in
the table and heartbeats belong to one connection and carry none.

``--worker-mode harness`` (alias ``echo``) runs scripted turns with no agent stack or model key. A
``turn.start`` may carry ``harness: {deltas, interval_s, clarify, clarify_after, error,
background_s}``: ``deltas`` streams ``"0 1 2 ..."`` (without it the turn echoes its ``text``), and
``clarify`` parks the turn on a real server->client ``clarify`` request."""

from __future__ import annotations

# First, like every entry point: stdio, import-path and environ-lifetime fixes (hermes_bootstrap).
# Only as ``python -m``: an importer keeps its own.
if __name__ == "__main__":
    import hermes_bootstrap

import argparse
import contextlib
import errno
import hmac
import json
import logging
import math
import os
import queue
import random
import secrets
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Generator, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

# The agent stack, the SQLite authority and the spawn environment are imported where they are used:
# together they cost seconds, and a harness host or a drill's gateway must boot in a fraction of one.

logger = logging.getLogger(__name__)

Frame = dict[str, Any]

DEFAULT_ADOPTION_WINDOW_SECS = 60.0
_REATTACH_ENV = "HERMES_COMPUTE_HOST_REATTACH"
_SECRET_ENV = "HERMES_COMPUTE_ADOPTION_SECRET"
_RING_FRAMES = 4096
_SETTLEMENT_FRAMES = 1024
_ATTACH_TIMEOUT_SECS = 5.0
_MAX_ATTACH_BYTES = 64 * 1024
# A gateway that stops reading is dropped after this long; its frames stay buffered for replay.
_SEND_TIMEOUT_SECS = 10.0
_DRAIN_SECS = 10.0
_MAX_SUN_PATH = 100  # sun_path holds 104 bytes on macOS/BSD, 108 on Linux; margin for the NUL
_TURN_ENDS = frozenset({"turn.end", "turn.error"})
_CONTROL_KINDS = frozenset({"respond", "interrupt", "control", "reload_mcp"})


class AdoptionRefused(RuntimeError):
    """The host refused this gateway's ``attach``. ``code`` is the wire code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def reattach_enabled() -> bool:
    """The switch a gateway must check before it wires any of this in. Off by default."""
    # health: allow HX002 -- rollout kill switch of an off-by-default prototype, read by operators' drills
    return os.environ.get(_REATTACH_ENV) == "1"


def jittered_handoff_advisory(
    *, active_turns: int, min_ms: int = 250, max_ms: int = 15000, rng: random.Random | None = None) -> Frame | None:
    """The reconnect hint for one client before a handoff, or None for a client with a turn running
    (its stream must not be cut). The jitter spreads the idle ones over the window."""
    if active_turns > 0:
        return None
    if not 0 <= min_ms <= max_ms:
        raise ValueError(f"invalid reconnect window: {min_ms}..{max_ms} ms")
    delay = (rng or random).randint(min_ms, max_ms)
    return {"jsonrpc": "2.0", "method": "event",
            "params": {"type": "runtime.handoff", "payload": {"reconnect_delay_ms": delay}}}


# ── adoption secret ──────────────────────────────────────────────────────────

def create_adoption_secret(path: str | Path) -> str:
    """Write a fresh secret to a new ``0600`` file. Refuses an existing path."""
    secret = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(secret)
    return secret


def read_adoption_secret(path: str | Path | None = None) -> str:
    """The secret from a private file, or from the environment, which it is then removed from so no
    tool subprocess inherits it. Never taken from argv: any local user can read that."""
    if path is None:
        # health: allow HX002 -- one-shot credential handed to a child, not a setting
        secret = os.environ.pop(_SECRET_ENV, "")
        source = _SECRET_ENV
    else:
        source = str(path)
        with open(path, encoding="utf-8-sig") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():  # windows-footgun: ok — AF_UNIX host, POSIX only
                raise PermissionError(f"adoption secret file must be a regular 0600 file owned by this user: {path}")
            secret = handle.read()
    secret = secret.strip()
    if not secret:
        raise ValueError(f"empty adoption secret: {source}")
    return secret


# ── transport ────────────────────────────────────────────────────────────────

@contextlib.contextmanager
def _socket_address(path: Path) -> Generator[str]:
    """``path`` as AF_UNIX accepts it: a path too long for sun_path goes through its directory's fd
    (Linux; elsewhere the kernel refuses the long path itself)."""
    if len(os.fsencode(path)) <= _MAX_SUN_PATH or not Path("/proc/self/fd").is_dir():
        yield str(path)
        return
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield f"/proc/self/fd/{fd}/{path.name}"
    finally:
        os.close(fd)


def _connect(path: Path, timeout: float) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        with _socket_address(path) as address:
            sock.connect(address)
    except BaseException:
        sock.close()
        raise
    return sock


def _encode(frame: Mapping[str, Any]) -> bytes:
    return json.dumps(frame, separators=(",", ":"), ensure_ascii=False).encode("utf-8", errors="replace") + b"\n"


class _FrameSocket:
    """Line-delimited JSON over one connected stream. One reader; senders serialize themselves."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        # Bounds a send. A read that times out just waits again.
        sock.settimeout(_SEND_TIMEOUT_SECS)
        self._buffer = bytearray()

    def send(self, *encoded: bytes) -> None:
        for line in encoded:
            self._sock.sendall(line)

    def read(self, *, deadline: float | None = None, limit: int | None = None) -> Frame | None:
        """The next object, or None at EOF. Raises ``ValueError`` on anything else."""
        scanned = 0
        while (end := self._buffer.find(b"\n", scanned)) < 0:
            scanned = len(self._buffer)
            if limit is not None and scanned > limit:
                raise ValueError("frame too large")
            if deadline is not None:  # each time round: a peer that drips bytes gains nothing
                self._sock.settimeout(max(0.01, deadline - time.monotonic()))
            try:
                chunk = self._sock.recv(65536)
            except TimeoutError:
                if deadline is not None:
                    raise
                continue
            if not chunk:
                return None
            self._buffer += chunk
        line = bytes(self._buffer[:end])
        del self._buffer[:end + 1]
        if deadline is not None:
            self._sock.settimeout(_SEND_TIMEOUT_SECS)
        frame = json.loads(line)
        if not isinstance(frame, dict):
            raise ValueError("frame must be an object")
        return frame

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)  # wakes a reader blocked in recv
        self._sock.close()


# ── workers ──────────────────────────────────────────────────────────────────

class _Worker(Protocol):
    def handle_frame(self, frame: Frame) -> None: ...

    def busy_sids(self) -> set[str]:
        """Sessions with work of any kind: a turn, or something that outlives one."""
        ...

    def stop(self, *, reason: str, wait: float) -> None: ...


@dataclass(eq=False)
class _HarnessTurn:
    sid: str
    request_id: str
    text: str
    script: Mapping[str, Any]
    stop: threading.Event = field(default_factory=threading.Event)
    answered: threading.Event = field(default_factory=threading.Event)
    question_id: str = ""
    answer: Any = None

    def chunks(self) -> list[str]:
        if "deltas" in self.script:
            return [f"{index} " for index in range(int(self.script["deltas"]))]
        return [f"{word} " for word in self.text.split()]


class _HarnessWorker:
    """Scripted turns that speak ``ComputeHost``'s frames, so a drill can kill and restart real
    gateway processes around them in seconds."""

    def __init__(self, emit: Callable[[Frame], None], boot_id: str) -> None:
        self._emit = emit
        self._boot_id = boot_id
        self._lock = threading.Lock()
        self._turns: dict[str, _HarnessTurn] = {}  # sid -> running turn
        self._background: dict[str, float] = {}  # sid -> when its leftover work ends
        self._versions: dict[str, int] = {}
        self._threads: list[threading.Thread] = []
        self._handlers: dict[str, Callable[[Frame, str, str], None]] = {
            "turn.start": self._start, "respond": self._respond, "interrupt": self._interrupt,
            "control": self._control, "reload_mcp": self._reload_mcp}

    def handle_frame(self, frame: Frame) -> None:
        kind, sid, rid = (str(frame.get(key) or "") for key in ("type", "sid", "request_id"))
        handler = self._handlers.get(kind)
        if handler is None:
            self._emit({"type": "error", "request_id": rid, "message": f"unknown frame type: {kind}"})
        else:
            handler(frame, sid, rid)

    def busy_sids(self) -> set[str]:
        with self._lock:
            now = time.monotonic()
            return {*self._turns, *(sid for sid, until in self._background.items() if until > now)}

    def stop(self, *, reason: str, wait: float) -> None:
        deadline = time.monotonic() + wait
        with self._lock:
            turns, threads = list(self._turns.values()), list(self._threads)
        for turn in turns:
            turn.stop.set()
            turn.answered.set()
        for thread in threads:  # the thread, not the turn: its ``turn.end`` comes last
            thread.join(max(0.0, deadline - time.monotonic()))

    def _reply(self, kind: str, sid: str, rid: str, **extra: Any) -> None:
        self._emit({"type": kind, "sid": sid, "request_id": rid, "boot_id": self._boot_id, **extra})

    def _event(self, kind: str, sid: str, payload: Frame) -> None:
        self._emit({"type": "rpc", "sid": sid, "message": {"jsonrpc": "2.0", "method": "event", "params": {
            "type": kind, "session_id": sid, "payload": payload}}})

    def _start(self, frame: Frame, sid: str, rid: str) -> None:
        script = frame.get("harness")
        turn = _HarnessTurn(sid, rid, str(frame.get("text") or ""), script if isinstance(script, dict) else {})
        with self._lock:
            busy = sid in self._turns
            if not busy:
                self._turns[sid] = turn
        if busy or not sid:
            self._reply("turn.error", sid, rid, message="session busy" if busy else "sid required")
            return
        # health: allow HX012 -- the harness host serves one home and reads no profile state
        thread = threading.Thread(target=self._run, args=(turn,), name=f"harness-turn-{sid}", daemon=True)
        with self._lock:
            self._threads = [*(old for old in self._threads if old.is_alive()), thread]
            thread.start()

    def _run(self, turn: _HarnessTurn) -> None:
        script, sid, rid = turn.script, turn.sid, turn.request_id
        chunks, clarify = turn.chunks(), script.get("clarify")
        ask_after = min(int(script.get("clarify_after", 2)), len(chunks))
        self._reply("turn.started", sid, rid)
        for index in range(len(chunks) + 1):
            if index == ask_after and clarify and not turn.stop.is_set():
                self._ask(turn, clarify if isinstance(clarify, str) else "Continue?")
            if index == len(chunks) or turn.stop.wait(float(script.get("interval_s", 0.02))):
                break
            self._event("message.delta", sid, {"text": chunks[index]})
        with self._lock:
            version = self._versions[sid] = self._versions.get(sid, 0) + 1
            if background := float(script.get("background_s", 0)):
                self._background[sid] = time.monotonic() + background
            self._turns.pop(sid, None)
        if script.get("error"):
            self._reply("turn.error", sid, rid, reason="exception", message=str(script["error"]))
            return
        self._reply("turn.end", sid, rid, interrupted=turn.stop.is_set(), text=turn.text, answer=turn.answer,
                    session_key=sid, history_version=version, message_count=2 * version)

    def _ask(self, turn: _HarnessTurn, question: str) -> None:
        turn.question_id = f"srq-{uuid.uuid4().hex[:12]}"
        self._emit({"type": "rpc", "sid": turn.sid, "message": {
            "jsonrpc": "2.0", "id": turn.question_id, "method": "clarify",
            "params": {"session_id": turn.sid, "question": question, "choices": []}}})
        turn.answered.wait()
        self._event("request.cancel", turn.sid, {
            "id": turn.question_id, "method": "clarify", "reason": "interrupted" if turn.stop.is_set() else "resolved"})

    def _respond(self, frame: Frame, sid: str, rid: str) -> None:
        raw = frame.get("params")
        params: Frame = raw if isinstance(raw, dict) else {}
        raw = params.get("frame")
        answer: Frame = raw if isinstance(raw, dict) else {}
        status = "expired"
        with self._lock:
            turn = self._turns.get(sid)
            if (turn is not None and turn.question_id and turn.question_id == answer.get("id")
                    and not turn.answered.is_set()):
                turn.answer, status = answer.get("result"), "ok"
                turn.answered.set()
        self._reply("respond.ack", sid, rid, response={
            "jsonrpc": "2.0", "id": rid, "result": {"status": status}})

    def _interrupt(self, frame: Frame, sid: str, rid: str) -> None:
        with self._lock:
            turn = self._turns.get(sid)
        if turn is not None:
            turn.stop.set()
            turn.answered.set()
        self._reply("interrupt.ack", sid, rid, applied=turn is not None)

    def _control(self, frame: Frame, sid: str, rid: str) -> None:
        self._reply("control.ack", sid, rid, route_name=str(frame.get("route_name") or ""),
                    session_key=sid, history_version=self._versions.get(sid, 0))

    def _reload_mcp(self, frame: Frame, sid: str, rid: str) -> None:
        self._reply("reload_mcp.ack", sid, rid, response={"jsonrpc": "2.0", "id": rid, "result": {}})


def _real_worker(emit: Callable[[Frame], None], boot_id: str) -> _Worker:
    """``ComputeHost`` over the socket: same turns, controls and answers, another pipe.

    Imported here: the agent stack costs seconds that the harness, the client and the coordinator
    never need."""
    os.environ["HERMES_COMPUTE_HOST_CHILD"] = "1"
    from tui_gateway import server
    from tui_gateway.compute_host import ComputeHost, _host_open_work, _idle_candidate, now_ns

    class SocketComputeHost(ComputeHost):
        def __init__(self) -> None:
            super().__init__()
            self._boot_id = boot_id
            server.register_live_transport(self._transport)

        def emit(self, frame: Frame) -> None:
            frame.setdefault("host_ns", now_ns())
            emit(frame)

        def _parent_guard_loop(self) -> None:
            """Losing its parent is the point; the adoption window is what bounds an orphan."""

        def busy_sids(self) -> set[str]:
            with self._turn_futures_lock:
                busy = {sid for future, sid in self._turn_futures.items() if not future.done()}
            for sid, session in list(server._sessions.items()):
                if sid not in busy and session.get("agent") is not None and self._holds_work(sid, session):
                    busy.add(sid)
            return busy

        def _holds_work(self, sid: str, session: dict) -> bool:
            if not _idle_candidate(session, math.inf):
                return True
            try:
                with server._session_profile_runtime_scope(session, hydrate_secrets=False):
                    return _host_open_work(server, sid, session)
            except Exception:  # health: allow BLE001 -- work that cannot be ruled out keeps the host alive
                logger.warning("open-work check failed; keeping the compute host", exc_info=True)
                return True

        def stop(self, *, reason: str, wait: float) -> None:
            server.unregister_live_transport(self._transport)
            self.shutdown(reason=reason, wait=wait)

    return SocketComputeHost()


_WORKERS: dict[str, Callable[[Callable[[Frame], None], str], _Worker]] = {
    "real": _real_worker, "harness": _HarnessWorker, "echo": _HarnessWorker}


# ── host ─────────────────────────────────────────────────────────────────────

class DetachableComputeHostServer:
    """A compute host on a private Unix socket, serving one gateway at a time.

    With no gateway attached (not yet, detached, or lost without a word) it keeps working and
    buffering, and stops once the adoption window passes."""

    def __init__(
        self, socket_path: str | Path, *, adoption_secret: str,
        adoption_window_s: float = DEFAULT_ADOPTION_WINDOW_SECS, boot_id: str | None = None,
        generation_id: str | None = None, worker_mode: str = "real") -> None:
        if not adoption_secret:
            raise ValueError("adoption secret required")
        self.socket_path = Path(socket_path)
        self.boot_id = boot_id or uuid.uuid4().hex
        self.generation_id = generation_id or f"detached-{self.boot_id[:12]}"
        self._secret = adoption_secret.encode("utf-8")
        self._window = _adoption_window(adoption_window_s)
        self._make_worker = _WORKERS[worker_mode]
        self._worker: _Worker | None = None
        # Guards everything below, and keeps the socket's frame order equal to ``seq`` order.
        self._lock = threading.RLock()
        self._changed = threading.Condition(self._lock)
        self._link: _FrameSocket | None = None
        self._epoch = 0
        self._orphan_deadline: float | None = None
        self._stop_reason = ""
        self._seq = 0
        self._ring: deque[tuple[int, bytes]] = deque(maxlen=_RING_FRAMES)
        # Answers and turn ends again, on their own: a long detached stream must not push the one
        # frame that settles a turn out of the ring.
        self._settlements: deque[tuple[int, bytes]] = deque(maxlen=_SETTLEMENT_FRAMES)
        self._turns: dict[str, str] = {}  # request id -> sid
        self._controls: dict[str, str] = {}
        self._open_requests: dict[str, Frame] = {}
        self._inbox: queue.SimpleQueue[Frame | None] = queue.SimpleQueue()
        self._listener: socket.socket | None = None
        self._inode: tuple[int, int] | None = None
        self._frame_handlers: dict[str, Callable[[_FrameSocket, Frame], bool]] = {
            "status": self._on_status, "detach": self._on_detach, "shutdown": self._on_shutdown}

    # ── lifecycle ──

    def start(self) -> None:
        """Bind, then serve on background threads. A gateway may connect while the worker is still
        loading; the adoption window starts once it can be answered."""
        self._listener = self._bind()
        try:
            self._worker = self._make_worker(self.emit, self.boot_id)
        except BaseException:
            self._close("boot failed")
            raise
        with self._changed:
            self._orphan_deadline = time.monotonic() + self._window
        self._thread(self._dispatch_loop, "detached-host-dispatch")
        self._thread(self._accept_loop, "detached-host-accept")

    def serve_forever(self) -> int:
        """Run until told to stop or orphaned past the window. Returns the exit status, 0."""
        if self._listener is None:
            self.start()
        with self._changed:
            while not self._stop_reason:
                if self._orphan_deadline is None:
                    self._changed.wait()
                elif (remaining := self._orphan_deadline - time.monotonic()) > 0:
                    self._changed.wait(remaining)
                else:
                    self._stop_reason = "orphan"
            reason, held = self._stop_reason, len(self._turns)
        logger.info("detached compute host stopping: reason=%s turns=%s", reason, held)
        self._close(reason)
        return 0

    def stop(self, reason: str = "shutdown") -> None:
        """Ask ``serve_forever`` to drain and return."""
        with self._changed:
            self._stop_reason = self._stop_reason or reason
            self._changed.notify_all()

    def _close(self, reason: str) -> None:
        """No new gateway from here; the attached one still gets what the drain produces."""
        if self._listener is not None:
            with contextlib.suppress(OSError):
                self._listener.shutdown(socket.SHUT_RDWR)  # close() alone leaves accept() blocked on Linux
            self._listener.close()
        self._unlink_socket()
        if self._worker is not None:
            self._worker.stop(reason=reason, wait=_DRAIN_SECS)
        self._inbox.put(None)
        with self._lock:
            link, self._link = self._link, None
        if link is not None:
            link.close()

    def _bind(self) -> socket.socket:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._clear_stale_socket()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        previous = os.umask(0o177)  # private from the first instant, not after a chmod
        try:
            with _socket_address(self.socket_path) as address:
                listener.bind(address)
        except BaseException:
            listener.close()
            raise
        finally:
            os.umask(previous)
        info = self.socket_path.lstat()
        self._inode = (info.st_dev, info.st_ino)
        if info.st_mode & 0o077:
            listener.close()
            self._unlink_socket()
            raise PermissionError(f"filesystem cannot hold a private socket: {self.socket_path}")
        listener.listen(8)
        return listener

    def _clear_stale_socket(self) -> None:
        """Remove a socket nobody serves any more; never a live host's, and never another file."""
        try:
            mode = self.socket_path.lstat().st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(mode):
            raise FileExistsError(errno.EEXIST, "not a socket", str(self.socket_path))
        try:
            _connect(self.socket_path, 1.0).close()
        except ConnectionRefusedError:
            self.socket_path.unlink(missing_ok=True)
            return
        raise OSError(errno.EADDRINUSE, "another compute host is serving here", str(self.socket_path))

    def _unlink_socket(self) -> None:
        with contextlib.suppress(OSError):
            info = self.socket_path.lstat()
            if (info.st_dev, info.st_ino) == self._inode:
                self.socket_path.unlink()

    def _thread(self, target: Callable[..., None], name: str, *args: Any) -> None:
        # health: allow HX012 -- the host process serves one gateway; each turn binds its own profile scope
        threading.Thread(target=target, args=args, name=name, daemon=True).start()

    # ── outbound ──

    def emit(self, frame: Frame) -> None:
        """Number, buffer and, with a gateway attached, send one worker frame."""
        kind = str(frame.get("type") or "")
        with self._lock:
            if kind == "hb":  # stale by the time anyone could replay it
                self._send_locked(_encode(frame))
                return
            encoded = _encode({**frame, "seq": self._seq + 1})  # raises before the number is spent
            self._seq += 1
            self._ring.append((self._seq, encoded))
            if self._settle_locked(kind, frame):
                self._settlements.append((self._seq, encoded))
            self._send_locked(encoded)

    def _settle_locked(self, kind: str, frame: Frame) -> bool:
        """Track what ``frame`` answers, asks or withdraws. True when a replay must not lose it."""
        rid = str(frame.get("request_id") or "")
        if kind in _TURN_ENDS:
            self._turns.pop(rid, None)
            return True
        if kind.endswith((".ack", ".error")) or kind == "error":
            self._controls.pop(rid, None)
            return True
        message = frame.get("message")
        if kind != "rpc" or not isinstance(message, dict):
            return False
        raw = message.get("params")
        params: Frame = raw if isinstance(raw, dict) else {}
        if isinstance(message.get("id"), str) and message.get("method") not in (None, "event"):
            self._open_requests[message["id"]] = message
            return True
        if params.get("type") == "request.cancel" and isinstance(params.get("payload"), dict):
            self._open_requests.pop(str(params["payload"].get("id") or ""), None)
            return True
        return False

    def _send_locked(self, *encoded: bytes) -> None:
        if self._link is None:
            return
        try:
            self._link.send(*encoded)
        except OSError:
            logger.warning("gateway stopped reading; buffering until it attaches again")
            self._drop_link_locked(self._link)

    def _drop_link_locked(self, link: _FrameSocket) -> None:
        """``link`` is gone. With no other gateway attached, the adoption window starts now."""
        if self._link is link:
            self._link = None
        if self._link is None and self._orphan_deadline is None:
            self._orphan_deadline = time.monotonic() + self._window
            self._changed.notify_all()
        link.close()

    # ── inbound ──

    def _accept_loop(self) -> None:
        assert self._listener is not None
        while True:
            try:
                sock, _address = self._listener.accept()
            except OSError:
                return  # closed
            self._thread(self._serve_connection, "detached-host-connection", _FrameSocket(sock))

    def _serve_connection(self, link: _FrameSocket) -> None:
        try:
            first = link.read(deadline=time.monotonic() + _ATTACH_TIMEOUT_SECS, limit=_MAX_ATTACH_BYTES)
            if first is None or not self._attach(link, first):
                link.close()
                return
            while (frame := link.read()) is not None and self._handle(link, frame):
                pass
        except (OSError, ValueError) as exc:
            logger.debug("gateway connection ended: %s", exc)
        with self._lock:
            self._drop_link_locked(link)

    def _attach(self, link: _FrameSocket, frame: Frame) -> bool:
        # The secret is judged first and alone: a stranger learns nothing else about this host.
        if not hmac.compare_digest(str(frame.get("secret") or "").encode("utf-8"), self._secret):
            return self._refuse(link, "permission_denied", "adoption secret rejected")
        epoch, last_seq = frame.get("epoch"), frame.get("last_seq", 0)
        if frame.get("type") != "attach" or type(epoch) is not int or type(last_seq) is not int or last_seq < 0:
            return self._refuse(link, "invalid_attach", "attach needs an integer epoch and last_seq >= 0")
        busy = self._busy_sids()
        with self._changed:
            if self._stop_reason:
                return self._refuse(link, "closing", "compute host is shutting down")
            if epoch < self._epoch:
                return self._refuse(link, "stale_epoch", f"epoch {self._epoch} already owns this host")
            if self._link is not None:
                self._link.close()  # superseded: the same gateway reconnecting, or the next epoch
            self._link, self._epoch, self._orphan_deadline = None, epoch, None
            missed = {seq: line for seq, line in (*self._settlements, *self._ring) if seq > last_seq}
            link.send(_encode({
                "type": "attach.ack", "ok": True, "boot_id": self.boot_id, "generation_id": self.generation_id,
                "pid": os.getpid(), "epoch": epoch, **self._status_locked(busy), "replayed_count": len(missed),
                # Frames older than the ring are gone; turn ends and answers are kept longer.
                "replay_gap": bool(self._ring) and self._ring[0][0] > last_seq + 1}))
            link.send(*(missed[seq] for seq in sorted(missed)))
            self._link = link
        logger.info("gateway epoch %s attached; replayed %s frame(s)", epoch, len(missed))
        return True

    @staticmethod
    def _refuse(link: _FrameSocket, code: str, message: str) -> bool:
        logger.warning("gateway attach refused: %s", code)
        link.send(_encode({"type": "attach.error", "ok": False, "code": code, "message": message}))
        return False

    def _handle(self, link: _FrameSocket, frame: Frame) -> bool:
        """One frame from an attached gateway. False ends the connection."""
        with self._lock:
            if self._link is not link:
                return False  # a newer gateway took over while this frame was in flight
        handler = self._frame_handlers.get(str(frame.get("type") or ""))
        if handler is not None:
            return handler(link, frame)
        kind, sid = str(frame.get("type") or ""), str(frame.get("sid") or "")
        rid = str(frame.get("request_id") or uuid.uuid4().hex)
        with self._lock:
            if self._stop_reason:
                self.emit({"type": "turn.error" if kind == "turn.start" else "error", "sid": sid,
                           "request_id": rid, "message": "compute host is shutting down"})
                return True
            if kind == "turn.start":
                self._turns[rid] = sid
            elif kind in _CONTROL_KINDS:
                self._controls[rid] = sid
        # A control may block for minutes. Off this thread, status and detach still answer.
        self._inbox.put({**frame, "request_id": rid})
        return True

    def _dispatch_loop(self) -> None:
        assert self._worker is not None
        while (frame := self._inbox.get()) is not None:
            try:
                self._worker.handle_frame(frame)
            except Exception as exc:  # health: allow BLE001 -- the frame's one reply, and the next frame's turn
                logger.exception("compute host frame handler failed")
                self.emit({"type": "turn.error" if frame.get("type") == "turn.start" else "error",
                           "sid": frame.get("sid"), "request_id": frame["request_id"], "message": str(exc)})

    def _busy_sids(self) -> set[str]:
        """Asked without ``_lock``: a turn thread may be waiting for it with a session lock held."""
        return self._worker.busy_sids() if self._worker is not None else set()

    def _status_locked(self, busy: set[str]) -> Frame:
        sids = {*busy, *self._turns.values(), *self._controls.values()} - {""}
        return {"open_work": bool(sids or self._turns or self._controls or self._open_requests),
                "pending_turns": list(self._turns), "pending_controls": list(self._controls),
                "turn_sids": dict(self._turns), "active_sids": sorted(sids),
                "open_requests": list(self._open_requests.values()), "last_seq": self._seq}

    def _on_status(self, link: _FrameSocket, frame: Frame) -> bool:
        busy = self._busy_sids()
        with self._lock:
            link.send(_encode({"type": "status.ack", "request_id": frame.get("request_id"),
                               "boot_id": self.boot_id, **self._status_locked(busy)}))
        return True

    def _on_detach(self, link: _FrameSocket, frame: Frame) -> bool:
        try:
            window = _adoption_window(frame.get("adoption_window_s", self._window))
        except (TypeError, ValueError) as exc:
            with self._lock:
                link.send(_encode({"type": "error", "request_id": frame.get("request_id"), "message": str(exc)}))
            return True
        with self._changed:
            if self._link is not link:
                return False
            self._link = None  # nothing follows the ack here: later frames wait for the next gateway
            self._orphan_deadline = time.monotonic() + window
            self._changed.notify_all()
            link.send(_encode({"type": "detach.ack", "request_id": frame.get("request_id"), "ok": True,
                               "last_seq": self._seq, "adoption_window_s": window}))
        return False

    def _on_shutdown(self, link: _FrameSocket, frame: Frame) -> bool:
        with self._lock:
            link.send(_encode({"type": "shutdown.ack", "request_id": frame.get("request_id"), "ok": True}))
        self.stop("shutdown")
        return True


def _adoption_window(value: Any) -> float:
    window = float(value)
    if not math.isfinite(window) or window < 0:
        raise ValueError(f"adoption window must be a finite number of seconds >= 0: {value!r}")
    return window


def spawn_detached_host(
    socket_path: str | Path, *, secret_file: str | Path, adoption_window_s: float = DEFAULT_ADOPTION_WINDOW_SECS,
    worker_mode: str = "real", boot_id: str | None = None, generation_id: str | None = None,
    env: Mapping[str, str] | None = None, log_path: str | Path | None = None) -> subprocess.Popen[bytes]:
    """Start a host in its own session. Returns at once; ``DetachableHostClient.attach`` waits for
    the socket. ``env`` adds to the credentialed Hermes subprocess environment."""
    from hermes_cli._startup_fast import project_root_str
    from terminal_backends.local import hermes_subprocess_env
    root = project_root_str()
    child_env = {**hermes_subprocess_env(inherit_credentials=True), **(env or {})}
    child_env.pop(_SECRET_ENV, None)
    child_env["PYTHONPATH"] = os.pathsep.join(filter(None, (root, child_env.get("PYTHONPATH"))))
    argv = [sys.executable, "-m", "tui_gateway.compute_host_detach", "--socket", str(socket_path),
            "--adoption-secret-file", str(secret_file), "--adoption-window", str(adoption_window_s),
            "--worker-mode", worker_mode]
    for flag, value in (("--boot-id", boot_id), ("--generation-id", generation_id)):
        if value:
            argv += [flag, value]
    with open(log_path or os.devnull, "ab") as log:
        return subprocess.Popen(
            argv, cwd=root, env=child_env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            # detached-spawn: ok — outliving the gateway is its purpose; it exits by itself once its adoption window passes with no gateway attached
            start_new_session=True)


# ── gateway side ─────────────────────────────────────────────────────────────

class DetachableHostClient:
    """One gateway's connection to a detachable host.

    ``on_frame`` gets every numbered frame once and in order, on the reader thread, so it must not
    wait for an answer from this client. ``last_seq`` is the last frame it has finished with: what the
    next gateway resumes from."""

    def __init__(
        self, socket_path: str | Path, *, adoption_secret: str, epoch: int, last_seq: int = 0,
        on_frame: Callable[[Frame], None] | None = None, connect_timeout_s: float = 30.0) -> None:
        self.socket_path = Path(socket_path)
        self.epoch = epoch
        self.last_seq = last_seq
        self.closed = threading.Event()
        self._secret = adoption_secret
        self._on_frame = on_frame or (lambda _frame: None)
        self._connect_timeout = connect_timeout_s
        self._link: _FrameSocket | None = None
        self._send_lock = threading.Lock()
        self._waiters: dict[str, queue.Queue[Frame | None]] = {}

    def attach(self, *, start: bool = True) -> Frame:
        """Connect and authenticate. Returns ``attach.ack``. A socket that is not there yet is retried
        for ``connect_timeout_s`` (the host may still be booting). ``start=False`` holds the replay
        back until :meth:`start`."""
        deadline = time.monotonic() + self._connect_timeout
        while True:
            try:
                sock = _connect(self.socket_path, max(1.0, deadline - time.monotonic()))
                break
            except (FileNotFoundError, ConnectionRefusedError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
        link = _FrameSocket(sock)
        try:
            link.send(_encode({"type": "attach", "secret": self._secret, "epoch": self.epoch,
                               "last_seq": self.last_seq}))
            ack = link.read(deadline=max(deadline, time.monotonic() + _ATTACH_TIMEOUT_SECS))
            if ack is None:
                raise ConnectionError("compute host closed the connection during attach")
            if ack.get("type") != "attach.ack":
                raise AdoptionRefused(str(ack.get("code") or "invalid_attach"), str(ack.get("message") or ack))
        except BaseException:
            link.close()
            raise
        self._link = link
        # A number from another host's life would make this one's frames look already seen.
        self.last_seq = min(self.last_seq, int(ack["last_seq"]))
        if start:
            self.start()
        return ack

    def start(self) -> None:
        """Begin delivering frames, the replay first."""
        from agent.memory_provider import spawn_context_thread
        spawn_context_thread(self._read_loop, name="detached-host-client").start()

    def _read_loop(self) -> None:
        assert self._link is not None
        try:
            while (frame := self._link.read()) is not None:
                self._deliver(frame)
        except (OSError, ValueError) as exc:
            logger.debug("detached compute host connection ended: %s", exc)
        finally:
            self.closed.set()
            for waiter in list(self._waiters.values()):
                waiter.put(None)

    def _deliver(self, frame: Frame) -> None:
        seq = frame.get("seq")
        if isinstance(seq, int):
            if seq <= self.last_seq:
                return
            try:
                self._on_frame(frame)
            except Exception:
                logger.exception("detached compute host frame callback failed")
            self.last_seq = seq
        kind = str(frame.get("type") or "")
        if kind.endswith((".ack", ".error")) or kind == "error":
            waiter = self._waiters.get(str(frame.get("request_id") or ""))
            if waiter is not None:
                waiter.put(frame)

    def send(self, frame: Frame) -> str:
        """Send one frame; returns its request id. Raises ``OSError`` when the host is gone."""
        request_id = str(frame.get("request_id") or uuid.uuid4().hex)
        if self._link is None or self.closed.is_set():
            raise ConnectionError("compute host is not attached")
        encoded = _encode({**frame, "request_id": request_id})
        with self._send_lock:
            try:
                self._link.send(encoded)
            except OSError:
                self._link.close()  # part of a line may be out: nothing after it would parse
                raise
        return request_id

    def request(self, frame: Frame, *, timeout: float = 15.0) -> Frame:
        """Send one frame and wait for the answer that carries its request id."""
        request_id = str(frame.get("request_id") or uuid.uuid4().hex)
        waiter: queue.Queue[Frame | None] = queue.Queue()
        self._waiters[request_id] = waiter
        try:
            self.send({**frame, "request_id": request_id})
            answer = waiter.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError(f"compute host did not answer {frame.get('type')} within {timeout}s") from None
        finally:
            self._waiters.pop(request_id, None)
        if answer is None:
            raise ConnectionError("compute host connection closed before it answered")
        return answer

    def submit_turn(self, frame: Frame) -> str:
        return self.send({**frame, "type": "turn.start"})

    def respond(self, sid: str, params: Frame, *, timeout: float = 15.0) -> Frame:
        return self.request({"type": "respond", "sid": sid, "params": params}, timeout=timeout)

    def interrupt(self, sid: str, *, timeout: float = 15.0) -> Frame:
        return self.request({"type": "interrupt", "sid": sid}, timeout=timeout)

    def control(self, sid: str, *, route_name: str, payload: Frame | None = None, timeout: float = 30.0) -> Frame:
        return self.request({**(payload or {}), "type": "control", "sid": sid, "route_name": route_name},
                            timeout=timeout)

    def status(self, *, timeout: float = 15.0) -> Frame:
        return self.request({"type": "status"}, timeout=timeout)

    def detach(self, *, adoption_window_s: float | None = None, timeout: float = 15.0) -> Frame:
        """Leave the host running for the next gateway. Everything before the ack has been
        delivered, so ``last_seq`` is exact when this returns."""
        window = {} if adoption_window_s is None else {"adoption_window_s": adoption_window_s}
        ack = self.request({"type": "detach", **window}, timeout=timeout)
        if ack.get("type") != "detach.ack":
            raise RuntimeError(f"compute host refused to detach: {ack.get('message')}")
        self.close()
        return ack

    def shutdown(self, *, timeout: float = 15.0) -> Frame:
        ack = self.request({"type": "shutdown"}, timeout=timeout)
        self.closed.wait(_DRAIN_SECS + 2)  # the host closes the connection once its turns have drained
        self.close()
        return ack

    def close(self) -> None:
        if self._link is not None:
            self._link.close()


@dataclass(frozen=True)
class DetachedExecution:
    """One turn's durable identity: its ``worker_executions`` row and its frame's ids."""

    execution_id: str
    session_id: str
    generation: int
    request_id: str
    sid: str


@dataclass(frozen=True)
class HandoffManifest:
    """What the next gateway needs to find and adopt a detached host. Names the secret's file, never
    the secret."""

    socket_path: str
    secret_file: str
    boot_id: str
    epoch: int
    last_seq: int
    executions: tuple[DetachedExecution, ...] = ()

    def save(self, path: str | Path) -> None:
        target = Path(path)
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(asdict(self), handle)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(target)

    @classmethod
    def load(cls, path: str | Path) -> HandoffManifest:
        raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        raw["executions"] = tuple(DetachedExecution(**item) for item in raw["executions"])
        return cls(**raw)


class EpochHandoffCoordinator:
    """Keeps a detached host's turns and their ``worker_executions`` rows (``kind='compute'``) in step
    across a gateway restart.

    Epoch N: ``connect()``, ``submit_turn()``, ``detach()``. Epoch N+1, after ``begin_runtime_epoch``:
    ``adopt(manifest)``, answer what is parked through ``client``, ``retire_when_drained()``.

    ``on_frame`` sees each frame after the coordinator has settled it, so a turn's execution is
    already closed when its ``turn.end`` arrives. A gateway killed without ``detach()`` leaves the
    manifest of its last submission: the next one then replays from there, frames already seen
    included."""

    def __init__(
        self, holder: Any, *, epoch: int, socket_path: str | Path, secret_file: str | Path,
        manifest_path: str | Path | None = None, on_frame: Callable[[Frame], None] | None = None,
        last_seq: int = 0, connect_timeout_s: float = 30.0) -> None:
        self._holder = holder
        self._epoch = epoch
        self._secret_file = str(secret_file)
        self._secret = read_adoption_secret(secret_file)
        self._manifest_path = Path(manifest_path) if manifest_path is not None else None
        self._on_frame = on_frame or (lambda _frame: None)
        self._lock = threading.Lock()
        self._live: dict[str, DetachedExecution] = {}  # request id -> execution
        self._sequences: dict[str, int] = {}  # execution id -> last receipt sequence
        self._boot_id = ""
        self._replay_end = 0
        self._unproven: set[str] = set()
        self.adopted: list[DetachedExecution] = []
        self.refused: dict[str, str] = {}
        self.lost: list[DetachedExecution] = []
        self.attach_ack: Frame = {}
        self.client = DetachableHostClient(
            socket_path, adoption_secret=self._secret, epoch=epoch, last_seq=last_seq, on_frame=self._deliver,
            connect_timeout_s=connect_timeout_s)

    def connect(self) -> Frame:
        """Attach to a host this epoch started."""
        ack = self.attach_ack = self.client.attach()
        self._boot_id = str(ack["boot_id"])
        self._save_manifest()
        return ack

    @classmethod
    def adopt(
        cls, holder: Any, *, epoch: int, manifest: HandoffManifest | str | Path,
        on_frame: Callable[[Frame], None] | None = None) -> EpochHandoffCoordinator:
        """Take over the host a previous epoch left behind.

        ``adopted`` are the executions this epoch now owns; ``refused`` maps the ones SQLite would
        not hand over to its reason (their session was reset, say); ``lost`` fills with adopted ones
        the host neither runs nor has an ending for. ``attach_ack["open_requests"]`` are the questions
        still waiting for an answer, whichever epoch first saw them. The replay starts only once
        ownership is settled, so no turn end can arrive before its execution can be closed.

        A host that is gone raises ``FileNotFoundError`` or ``ConnectionRefusedError`` at once; its
        executions then stay as the store's own crash recovery left them (``unknown``)."""
        path = None if isinstance(manifest, HandoffManifest) else Path(manifest)
        record = manifest if isinstance(manifest, HandoffManifest) else HandoffManifest.load(manifest)
        self = cls(holder, epoch=epoch, socket_path=record.socket_path, secret_file=record.secret_file,
                   manifest_path=path, on_frame=on_frame, last_seq=record.last_seq, connect_timeout_s=0.0)
        ack = self.attach_ack = self.client.attach(start=False)
        try:
            if ack["boot_id"] != record.boot_id:
                raise AdoptionRefused("boot_mismatch", "a different compute host answers on this socket")
            self._boot_id = record.boot_id
            for execution in record.executions:
                self._adopt_execution(execution)
        except BaseException:
            self.client.close()  # the host's adoption window starts over for whoever comes next
            raise
        self._replay_end = int(ack["last_seq"])
        self._unproven = {rid for rid in self._live if rid not in ack["pending_turns"]}
        self._save_manifest()
        if not ack["replayed_count"]:
            self._settle_unproven()
        self.client.start()
        return self

    def _adopt_execution(self, execution: DetachedExecution) -> None:
        from persistence.core.errors import AuthorityRefusal
        from persistence.sqlite.workers._executions import adopt_worker_execution
        try:
            row = adopt_worker_execution(
                self._holder, epoch=self._epoch, execution_id=execution.execution_id,
                session_id=execution.session_id, generation=execution.generation, adoption_secret=self._secret)
        except AuthorityRefusal as exc:
            if exc.reason == "stale_epoch":
                raise  # this whole gateway has been superseded, not one execution
            logger.warning("detached execution %s not adopted: %s", execution.execution_id, exc.reason)
            self.refused[execution.execution_id] = exc.reason
            return
        self._live[execution.request_id] = execution
        self._sequences[execution.execution_id] = int(row["last_sequence"])
        self.adopted.append(execution)

    def submit_turn(self, frame: Frame, *, session_id: str, generation: int,
                    execution_id: str | None = None) -> DetachedExecution:
        """Register the turn's execution, then send it. The row comes first: a turn the store does
        not know could not be adopted."""
        from persistence.sqlite.workers._executions import register_worker_execution
        request_id = str(frame.get("request_id") or uuid.uuid4().hex)
        execution = DetachedExecution(
            execution_id=execution_id or f"compute-host-{uuid.uuid4().hex}", session_id=session_id,
            generation=generation, request_id=request_id, sid=str(frame.get("sid") or ""))
        row = register_worker_execution(
            self._holder, epoch=self._epoch, execution_id=execution.execution_id, session_id=session_id,
            generation=generation, kind="compute", adoption_secret=self._secret)
        with self._lock:
            self._live[request_id] = execution
            self._sequences[execution.execution_id] = int(row["last_sequence"])
        try:
            self._save_manifest()
            self.client.submit_turn({**frame, "request_id": request_id})
        except ConnectionError:
            self._settle(request_id)  # never sent
            raise
        return execution

    def detach(self, *, adoption_window_s: float | None = None) -> HandoffManifest:
        """Hand the host to the next epoch and disconnect. Its turns keep running."""
        self.client.detach(adoption_window_s=adoption_window_s)
        return self._save_manifest()

    def retire_when_drained(self, *, timeout_s: float, poll_s: float = 0.25) -> bool:
        """Stop the host once it reports no open work. False if it still has some at the timeout."""
        deadline = time.monotonic() + timeout_s
        while self.client.status()["open_work"] is not False or self._live:
            if time.monotonic() >= deadline:
                return False
            time.sleep(poll_s)
        self.client.shutdown()
        if self._manifest_path is not None:
            self._manifest_path.unlink(missing_ok=True)
        return True

    def _save_manifest(self) -> HandoffManifest:
        with self._lock:
            manifest = HandoffManifest(
                socket_path=str(self.client.socket_path), secret_file=self._secret_file, boot_id=self._boot_id,
                epoch=self._epoch, last_seq=self.client.last_seq, executions=tuple(self._live.values()))
            if self._manifest_path is not None:
                manifest.save(self._manifest_path)
        return manifest

    def _deliver(self, frame: Frame) -> None:
        if frame.get("type") in _TURN_ENDS:
            self._settle(str(frame.get("request_id") or ""))
        try:
            self._on_frame(frame)
        finally:
            if self._unproven and frame["seq"] >= self._replay_end:
                self._settle_unproven()

    def _settle_unproven(self) -> None:
        """The replay is over: an execution the host is not running and did not end has no turn."""
        for request_id in self._unproven:
            if (execution := self._live.get(request_id)) is not None:
                logger.warning("detached execution %s has no turn on its host", execution.execution_id)
                self._settle(request_id)
                self.lost.append(execution)  # last: whoever sees it here finds its session free
        self._unproven = set()

    def _settle(self, request_id: str) -> None:
        """Close the turn's execution row, once."""
        from persistence.core.errors import AuthorityRefusal
        from persistence.sqlite.workers._receipt import mutate_worker_execution
        with self._lock:
            execution = self._live.pop(request_id, None)
        if execution is None:
            return
        try:
            mutate_worker_execution(
                self._holder, epoch=self._epoch, execution_id=execution.execution_id,
                session_id=execution.session_id, generation=execution.generation,
                sequence=self._sequences.pop(execution.execution_id) + 1, operation="execution.finish", payload={})
        except AuthorityRefusal as exc:  # reset or superseded meanwhile: the row is no longer this epoch's
            logger.warning("detached execution %s not closed: %s", execution.execution_id, exc.reason)


__all__ = [
    "AdoptionRefused", "DetachableComputeHostServer", "DetachableHostClient", "DetachedExecution",
    "EpochHandoffCoordinator", "HandoffManifest", "create_adoption_secret", "jittered_handoff_advisory",
    "read_adoption_secret", "reattach_enabled", "spawn_detached_host"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compute host that survives a gateway restart (opt-in)")
    parser.add_argument("--socket", required=True, help="Unix socket to serve (created 0600)")
    parser.add_argument("--adoption-secret-file", help=f"0600 file holding the secret; default ${_SECRET_ENV}")
    parser.add_argument("--adoption-window", type=_adoption_window, default=DEFAULT_ADOPTION_WINDOW_SECS,
                        help="seconds to keep running with no gateway attached")
    parser.add_argument("--boot-id")
    parser.add_argument("--generation-id")
    parser.add_argument("--worker-mode", choices=sorted(_WORKERS), default="real")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    server = DetachableComputeHostServer(
        args.socket, adoption_secret=read_adoption_secret(args.adoption_secret_file),
        adoption_window_s=args.adoption_window, boot_id=args.boot_id, generation_id=args.generation_id,
        worker_mode=args.worker_mode)
    for signum in (signal.SIGTERM, signal.SIGINT):
        # On its own thread: the handler interrupts ``serve_forever``, which may hold the lock ``stop`` needs.
        # health: allow HX012 -- process shutdown, no profile state
        signal.signal(signum, lambda *_: threading.Thread(target=server.stop, args=("sigterm",)).start())
    server.start()
    print(json.dumps({"type": "hello", "host_pid": os.getpid(), "boot_id": server.boot_id,
                      "generation_id": server.generation_id, "socket": str(server.socket_path),
                      "worker_mode": args.worker_mode}), flush=True)
    return server.serve_forever()


if __name__ == "__main__":  # pragma: no cover
    _status = main()
    logging.shutdown()
    # A turn that outlived the drain must not hold the exit; ``ComputeHost.close`` has flushed.
    os._exit(_status)
