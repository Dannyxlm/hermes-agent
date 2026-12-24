"""A thread chat whose brief is running, and the real background jobs its turn starts.

The profile is ``<tmp>/home``: point HERMES_HOME at it. A job runs until ``release``."""
import os
import shlex
from contextlib import contextmanager

from gateway.session_context import clear_session_vars, set_session_vars
from gateway.session_display import submission_turn_scope
from gateway.session_finite import TurnContinuation, continuation_scope, finite_turn_scope
from terminal_backends.process_registry import process_registry
from tests.fixtures.thread_waits import ThreadLedger
from tests.gateway.fixtures.storage_handles import storage_handle
from tests.waiting import wait_until

ROUTE = "agent:main:local:dm:thread"


class Thread:
    """A thread chat whose brief is running, and the jobs its turn starts."""

    def __init__(self, tmp_path):
        self.tmp, self.home, self._gates = tmp_path, tmp_path / "home", []
        self.ledger = ThreadLedger(storage_handle(self.home))
        self.ledger.brief("one")
        self.root = self.ledger.claim()

    @contextmanager
    def turn(self, mode="processes", root=True, **ids):
        """What the gateway binds around a turn of this chat: a brief's, or (``root=False``) a person's."""
        tokens = set_session_vars(platform="local", chat_id="thread", session_key=ROUTE, session_id="thread", **ids)
        continuation = TurnContinuation(mode, self.root.admission_id if root else None, self.root.admission_id, ROUTE)
        try:
            with finite_turn_scope(root), continuation_scope(continuation), \
                    submission_turn_scope(self.root.admission_id, "thread-send-one" if root else "typed"):
                yield
        finally:
            clear_session_vars(tokens)

    def job(self, name="job", code=0):
        """A command that runs until ``release`` and then prints ``<name> built``."""
        gate = self.tmp / name
        os.mkfifo(gate)
        self._gates.append(gate)
        return f"read _ < {shlex.quote(str(gate))}; echo {name} built; exit {code}"

    def release(self, name="job"):
        with open(self.tmp / name, "w", encoding="utf-8") as gate:
            gate.write("go\n")

    def finish(self, session_id, name="job"):
        self.release(name)
        wait_until(process_registry.get(session_id)._completion_event.is_set, what="the job ended")

    def end_jobs(self):
        """Let every job end by itself: one blocked on its gate sits out the whole grace period of a kill."""
        gates = [os.open(gate, os.O_RDWR | os.O_NONBLOCK) for gate in self._gates]
        try:
            for gate in gates:
                os.write(gate, b"go\n")
            wait_until(lambda: not process_registry._running, what="the jobs ended")
        finally:
            for gate in gates:
                os.close(gate)

    def wait(self, session_id):
        return self.ledger.wait(session_id)

    def config(self, text):
        (self.home / "config.yaml").write_text(text, encoding="utf-8")
