"""How a background process leaves the registry: its result is filed with the profile that started it, and then its
waiters and its notice go out.

Whatever ends a process (its own exit, a kill, a stopping gateway, a closed agent) runs in whichever profile called.
So each finish binds the owner's home itself: one profile's result must never be filed with another's, where nothing
that delivers it would look.
"""
from __future__ import annotations

import logging
import threading
import time
from contextlib import suppress

from terminal_backends.hosted_scope import producer_fields
from terminal_backends.process_registry_results import OWNER_UNAVAILABLE, retain_completed_result
from terminal_backends.teardown_scope import profile_home_scope
from tools.process_launches import end_process_wait, finish_process_launch
from tools.process_registry_delivery import completion_event

logger = logging.getLogger("terminal_backends.process_registry")


def owner_home_scope(session):
    """Run a body in the profile that started *session*; yields False when that profile cannot be loaded."""
    return profile_home_scope(session.owner_profile_home or None)


def being_filed(session) -> bool:
    """It ended, but its receipt is still being written: whoever goes by that receipt must look again later."""
    return getattr(session, "_filing_result", False) is True


class ProcessFinishMixin:
    _lock: threading.Lock
    _finished: dict

    def _move_to_finished(self, session) -> bool:
        """Move a session from running to finished.
        Idempotent: kill_process() and the reader thread can both call this; only
        the FIRST move enqueues the completion notification, so no duplicates.
        Returns True when this call owns finalization, not a durability guarantee."""
        with owner_home_scope(session) as owned:  # before the lock: binding a profile reads its config
            with self._lock:
                was_running = session.id in self._running
                # Whoever arms a notice after the claim publishes it (``arm_completion_notice``), so the owner
                # publishes only one armed before it.
                armed = session.notify_on_complete
                if was_running:
                    session._finish_claimed = session._filing_result = True
                    session.exited_at = time.time()
                    self._running.pop(session.id)
                    if session.expires_at:
                        self._expiry_changed.notify()
                self._finished[session.id] = session
            try:
                if was_running:
                    self._file_result(session, owned)
                self._release_job_group(session)
                if session._adoption_sentinel:
                    with suppress(OSError):
                        session._adoption_sentinel.unlink(missing_ok=True)
                # Release the retained Popen/PTY handles now: otherwise every
                # finished-but-unpruned session keeps its stdout pipe (or PTY master)
                # FD open until FINISHED_TTL_SECONDS elapses, and heavy background
                # churn can exhaust the gateway's FD limit. On the reader-thread path
                # the pipe is already at EOF; on the kill/reconcile paths the reader
                # may still be draining — its next read raises on the closed stream
                # and the loop exits, dropping at most the unread tail of a process
                # that was just killed. poll()/wait()/read_log() serve from the
                # buffered ``output_buffer``, never from the pipe.
                self._publish_finished(session, was_running and armed)
            finally:
                # The owner releases waiters only after its notice is queued (or its publish
                # failed, so a waiter never parks forever). A duplicate leaves the event to it.
                if was_running or not session._finish_claimed:
                    session._completion_event.set()
        return was_running

    def _file_result(self, session, owned: bool) -> None:
        """Attempt durability before the notice and the waiters' release, but never under the registry lock: this
        writes the launch store and the receipt, and the gateway's event loop takes that lock for every process
        lookup. The process has left ``_running``, so nobody files it again: a failure keeps a checkpoint snapshot,
        and must neither wedge a finite parent's wait nor swallow the notice. ``_filing_result`` covers the gap for
        those who read a finished process's receipt (``being_filed``)."""
        try:
            if owned:
                retain_completed_result(session)
            else:
                self._keep_result_for_next_boot(session)
        finally:
            session._filing_result = False

    def wait_until_filed(self, timeout: float = 5.0) -> None:
        """Give results still being written time to land: their threads are daemons, so a host that exits now would
        lose them. Bounded, the registry lock included, since storage may be what is stuck."""
        deadline = time.monotonic() + timeout
        if not self._lock.acquire(timeout=timeout):
            return
        try:
            filing = [s for s in self._finished.values() if s._filing_result]
        finally:
            self._lock.release()
        for session in filing:
            session._completion_event.wait(max(0.0, deadline - time.monotonic()))

    @staticmethod
    def _keep_result_for_next_boot(session) -> None:
        """The owner's config cannot be loaded, so its results directory is out of reach. The checkpoint keeps the
        result, as it does for a full disk."""
        session._result_persistence_error = OWNER_UNAVAILABLE
        logger.warning("Completed process %s has no durable result (%s)", session.id, OWNER_UNAVAILABLE)
        finish_process_launch(session)

    def _publish_finished(self, session, announce: bool) -> None:
        self._release_finished_handles(session)
        if not session.sandbox_key:
            self._write_checkpoint()
        # An awaited exit has one consumer, the gateway: its watcher delivers it, and its sweep an orphaned receipt.
        if announce and session.notify_on_complete and not session.awaited:
            event = completion_event(session)
            event.update(producer_fields(session.sandbox_key))
            if session.sandbox_key:
                event.pop("_process_result_home", None)
            self.completion_queue.put(event)

    def _close_reused_detached(self, session) -> None:
        """Close an entry whose PID was recycled onto another process.

        The stranger is not signalled, and no completion is queued: we never
        collected an exit status for the process we spawned.
        """
        with session._lock:
            if session.exited:
                return
            session._append_locked("", final=True)
            session.exited = True
        with self._lock:
            if session.id in self._running:
                session.exited_at = time.time()
                self._running.pop(session.id, None)
            self._finished[session.id] = session
        self._close_uncollected(session)

    def _prune_uncollected_detached(self, session):
        """Drop a recovered entry whose PID is gone, without inventing an exit.

        An owned systemd scope stays reachable so kill can still reap it. A
        scope-less entry is removed: poll/list must not report a collected exit.
        """
        with session._lock:
            session._append_locked("", final=True)
            session.exited = True
        with self._lock:
            self._running.pop(session.id, None)
            if session.systemd_unit:
                self._finished[session.id] = session
            else:
                self._finished.pop(session.id, None)
        self._close_uncollected(session)
        return session if session.systemd_unit else None

    def stop_waiting(self, session_id: str) -> None:
        """No brief waits for this process any more, though it may run on. Its watcher ends with that: a watched
        process holds up every idle restart."""
        session = self.get(session_id)
        if session is None:
            return
        session.awaited = session.notify_on_complete = False
        session.wait_given_up, session.watcher_interval = True, 0  # a later brief that waits for it gets its own watcher
        with owner_home_scope(session):
            self._write_checkpoint()

    def _close_uncollected(self, session) -> None:
        """It ended while no gateway held its handle: there is no result, and a brief waiting for one is told so."""
        self._write_checkpoint()
        session._completion_event.set()
        finish_process_launch(session)
        end_process_wait(session, "lost")
