"""One answer per identified ``prompt.submit``, within a fixed time from the frame's arrival.

A phone gives up on a send long before a busy backend does, and then cannot tell a lost message from a slow one. So
the answer to a ``prompt.submit`` that carries a ``submission_id`` is due ``BUDGET_S`` after the socket received the
frame, whatever the time went to: the queue of its lane, a session lock, attachments, the owner of the chat. The gate
is where the two possible answers race. The real outcome and the timer's ``pending`` each try to take it, one wins,
and the loser writes nothing. After ``pending`` the work goes on and the durable receipt
(:mod:`tui_gateway.submission_receipts`) carries its outcome.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar

logger = logging.getLogger(__name__)

#: From the arrival of the frame to its answer.
BUDGET_S = 15.0

#: The stages of the timing line, in milliseconds since the frame arrived; ``-`` for one this send did not go through.
STAGES = ("handler", "receipt_claim", "attachments", "route", "commit", "ack")

_current: ContextVar[ReplyGate | None] = ContextVar("submission_reply_gate", default=None)
_open_lock = threading.Lock()
#: Gates not finished yet, by sender and submission: a receipt asked for while the frame still queues is ``pending``.
_open: dict[tuple[str, str], int] = {}


class ReplyGate:
    """The single answer of one identified submission. Thread-safe: the timer runs on the socket's loop, the outcome
    comes from a worker. ``wired`` says that a dispatcher writes the answer and calls :meth:`finish` after it."""

    def __init__(self, principal: str, submission_id: str, *, arrived_at: float | None = None, wired: bool = False):
        self.principal, self.submission_id, self.wired = principal, submission_id, wired
        self.arrived_at = time.perf_counter() if arrived_at is None else arrived_at
        self._lock = threading.Lock()
        self._answer: str | None = None
        self._finished = False
        self._after_ack: list[Callable[[], None]] = []
        self._stages: list[tuple[str, float]] = []
        with _open_lock:
            _open[principal, submission_id] = _open.get((principal, submission_id), 0) + 1

    def remaining(self) -> float:
        return max(0.0, self.arrived_at + BUDGET_S - time.perf_counter())

    def _take(self, answer: str) -> bool:
        with self._lock:
            self._answer = self._answer or answer
            return self._answer == answer

    def take_outcome(self) -> bool:
        """Whether the real outcome is the answer to write. Asked again by the same request, it says the same."""
        return self._take("outcome")

    def take_pending(self) -> bool:
        """Whether ``pending`` is the answer to write, because no outcome came in time."""
        return self._take("pending")

    def mark(self, stage: str) -> None:
        """Note when ``stage`` was reached, for the timing line."""
        self._stages.append((stage, time.perf_counter() - self.arrived_at))

    def after_ack(self, work: Callable[[], None]) -> None:
        """Run ``work`` once the answer is on the wire; now when nothing would run it later."""
        with self._lock:
            if self.wired and not self._finished:
                self._after_ack.append(work)
                return
        work()

    def finish(self) -> None:
        """The request is over: log its stages and run what waited for the answer. Later calls do nothing."""
        with self._lock:
            if self._finished:
                return
            self._finished = True
        with _open_lock:
            key = self.principal, self.submission_id
            _open[key] -= 1
            if not _open[key]:
                del _open[key]
        self.mark("ack")
        reached = dict(self._stages)
        logger.info("prompt.submit timing submission=%s answer=%s recv=0 %s", self.submission_id, self._answer or "none",
                    " ".join(f"{stage}={reached[stage] * 1000:.0f}" if stage in reached else f"{stage}=-"
                             for stage in STAGES))
        for work in self._after_ack:
            work()


def is_open(principal: str, submission_id: str) -> bool:
    """Whether a frame carrying this submission is queued or being handled in this process."""
    with _open_lock:
        return (principal, submission_id) in _open


def current() -> ReplyGate | None:
    """The gate of the request this thread handles."""
    return _current.get()


def mark(stage: str) -> None:
    """:meth:`ReplyGate.mark` on the current request's gate, if it has one."""
    if (gate := _current.get()) is not None:
        gate.mark(stage)


def after_ack(work: Callable[[], None]) -> None:
    """Run ``work`` after the current request's answer, or now when the request has no gate."""
    gate = _current.get()
    if gate is None:
        work()
    else:
        gate.after_ack(work)


@contextmanager
def bound(gate: ReplyGate | None):
    token = _current.set(gate)
    try:
        yield gate
    finally:
        _current.reset(token)


def pending_frame(rid, submission_id: str) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "result": {"status": "pending", "submission_id": submission_id}}


def deliver(gate: ReplyGate | None, response: dict | None, write: Callable[[dict], object]) -> None:
    """Write ``response`` from a pool worker, unless ``pending`` already answered the request."""
    if response is not None and (gate is None or gate.take_outcome()):
        write(response)
    if gate is not None:
        gate.finish()
