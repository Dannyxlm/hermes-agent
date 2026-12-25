"""Which local background jobs die with their owner, for ProcessRegistry (process_identity layer 4)."""

import logging
import subprocess
import threading
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any, Optional

from agent.memory_provider import spawn_context_thread
from gateway.systemd_scope import _is_supervised_gateway_process, _stop_systemd_unit
from hermes_cli.process_identity import own_process_groups, release_process_groups, spawn_owned
from terminal_backends.environment_foreground import AdoptionRefused, ForegroundHandoff
from terminal_backends.process_registry_finish import owner_home_scope
from tools import process_launches

if TYPE_CHECKING:
    from terminal_backends.process_registry import ProcessSession

logger = logging.getLogger("terminal_backends.process_registry")
_TIMEOUT_ADOPTION_LIMIT = 4


class ProcessOwnershipMixin:
    """A local job's process group goes to the owner-death supervisor while the job's own process runs,
    so it dies with this process however this process dies (SIGKILL, OOM, crash): the agent-lifecycle
    sweeps only run while we are alive, and a killed CLI/TUI/worker left every job running on init.
    ``ProcessSession._owned_pgid`` is that group, cleared by the one release so a recycled pgid is
    never unregistered on someone else's behalf. The subclass supplies ``_terminate_host_pid``."""

    # Set by recover_from_checkpoint: this host re-adopts the jobs a crashed predecessor left
    # running, so its own jobs must outlive its crash the same way (see _owns_job).
    _jobs_outlive_host = False
    _owned_pgid_lock = threading.Lock()

    def _owns_job(self, persist_on_release: bool) -> bool:
        """Not owned, on purpose: ``persist_on_release`` jobs, which must outlive the agent (#41225);
        every job of a gateway, which re-adopts its jobs from the checkpoint after a crash (flagged by
        recover_from_checkpoint, which every gateway boot runs, checkpoint or not; a supervised gateway
        also before it gets there). The classic CLI, the TUI, the Desktop, ACP, cron and messaging all
        run their tools in a gateway, so their background jobs are not owned; a process that is not a
        gateway (a standalone serve with no session authority, the slash worker, an embedder of
        AIAgent) owns its jobs, and foreground commands are owned everywhere. Also not owned: every job of a
        managed worker, a per-turn interpreter whose jobs the next turn's worker adopts with their
        output log (worker_output_log); and Windows, where the layer-3 job object covers ownership."""
        from agent.runtime_session_store import is_worker_process
        from terminal_backends.process_registry import _IS_WINDOWS  # health: allow PLC0415 -- terminal_backends.process_registry imports this module at its top

        return not (_IS_WINDOWS or persist_on_release or self._jobs_outlive_host
                    or is_worker_process() or _is_supervised_gateway_process())

    def _spawn_job(self, session: Any, argv: list[str], persist_on_release: bool, **popen_kwargs) -> subprocess.Popen:
        """Start a pipe job in its own session, owned unless ``_owns_job`` says it must outlive us."""
        if self._owns_job(persist_on_release):
            proc = spawn_owned(argv, purpose="terminal-background", stdin=subprocess.DEVNULL, **popen_kwargs)
            session._owned_pgid = proc.pid
            return proc
        return subprocess.Popen(argv, start_new_session=True, stdin=subprocess.DEVNULL, **popen_kwargs)  # detached-spawn: ok — see _owns_job

    def _own_pty_job(self, session: Any, pty_proc: Any) -> None:
        """The PTY child leads its own session and group (pty.fork). Its hangup reaches only jobs that
        keep the default SIGHUP action; `nohup`/trap-HUP servers outlived a killed owner."""
        if self._owns_job(session.persist_on_release):
            own_process_groups([pty_proc.pid])
            session._owned_pgid = pty_proc.pid

    def transfer_ownership(self, session_id: str, *, from_owner: str, to_owner: str, to_task_id: str, to_session_key: str,
                           note: str = "", parent_session_id: str | None = None, awaited: bool | None = None,
                           notify_on_complete: bool | None = None) -> Any:
        """Move a RUNNING process from one owner to another under the registry lock. Ownership is the ``owner_task_id``
        field: completion notices are stamped from it at exit time and teardown kills by it, so flipping it here is the
        whole transfer. The routing and notify flags given (None keeps the current one) change in the same step, so an
        exit sees all of them or none. Returns the session, or None when it is unknown, already exited, or not owned by
        ``from_owner`` (the caller must not report a transfer that did not happen)."""
        session = self.get(session_id)
        given = {"parent_session_id": parent_session_id, "awaited": awaited, "notify_on_complete": notify_on_complete}
        with self._lock:
            if session is None or session.exited or session._finish_claimed or session.owner_task_id != from_owner:
                return None
            session.owner_task_id = to_owner
            session.task_id = to_task_id
            session.session_key = to_session_key
            session.handoff_note = note
            for name, value in given.items():
                if value is not None:
                    setattr(session, name, value)
            if awaited:
                session.wait_given_up = False  # its new brief's watcher must outlive the one that gave it up
            return session

    def adopt_local(
        self, proc: subprocess.Popen, *, command: str, cwd: Optional[str], task_id: str = "",
        session_key: str = "", owner_task_id: str = "", output_so_far: str = "",
        notify_on_complete: bool = True, persist_on_release: bool = False,
        max_lifetime_seconds: float | None = None, handoff: ForegroundHandoff | None = None,
        receipt: dict | None = None, prepare=None) -> "ProcessSession":
        """Take over a still-running foreground Popen as a tracked background session
        after a timeout or a user redirect. Only timeout adoptions have a lifetime cap.
        The caller has stopped its own drain thread; the registry's reader continues from
        the pipe's current position and ``output_so_far`` seeds the buffer so nothing
        already captured is lost."""
        session = self._new_session(command, task_id, owner_task_id, session_key, cwd)
        session.process = proc
        session.pid = proc.pid
        session.host_start_time = self._safe_host_start_time(session.pid)
        session.notify_on_complete = notify_on_complete
        session.persist_on_release = persist_on_release
        if max_lifetime_seconds is not None:
            session.expires_at = session.started_at + max_lifetime_seconds
        if prepare:
            prepare(session)
        if output_so_far:
            session.append_output(output_so_far)
        handed_pgid = getattr(proc, "_hermes_owned_pgid", None)
        self._take_handoff_group(session, proc)
        try:
            self._track_started(session, self._reader_loop, f"proc-reader-{session.id}",
                                handoff=handoff, receipt=receipt)
        except Exception:
            # The caller resumes its foreground wait: give it back its group, still covered.
            if handoff and handoff.claimed:
                raise
            if session._adoption_sentinel:
                with suppress(OSError):
                    session._adoption_sentinel.unlink(missing_ok=True)
            self._return_handoff_group(session, proc, handed_pgid)
            raise
        if session.expires_at:
            # SQLite contention must not hold the foreground open. The writer reconciles
            # a process that has already finished by the time the launch row commits.
            spawn_context_thread(process_launches.record_process_launch, args=(session,),
                                 name=f"proc-launch-{session.id}").start()
        else:
            process_launches.record_process_launch(session)
        return session

    def _reserve_adoption(self, session, handoff) -> None:
        """Called under _lock through reader start, insertion and receipt publication."""
        if (handoff and handoff.cancelled) or session.process.poll() is not None:
            raise AdoptionRefused
        if session.expires_at:
            active = sum(1 for s in self._running.values() if s.expires_at and not s.exited
                         and s.owner_profile_home == session.owner_profile_home
                         and s.session_key == session.session_key)
            if active >= _TIMEOUT_ADOPTION_LIMIT:
                raise AdoptionRefused
        if not handoff:
            return
        try:
            handoff.sentinel.touch(mode=0o600, exist_ok=False)
        except FileExistsError as exc:
            raise AdoptionRefused from exc  # the shell is already committing its snapshot
        session._adoption_sentinel = handoff.sentinel

    def _arm_expiry_locked(self) -> None:
        """One sleeper per registry, also woken for an earlier recovered deadline."""
        if self._expiry_thread is None or not self._expiry_thread.is_alive():
            # health: allow HX012 -- one registry serves all profiles, so bind each job's owner at expiry
            self._expiry_thread = threading.Thread(target=self._expire_jobs, daemon=True, name="proc-expiry")
            self._expiry_thread.start()
        self._expiry_changed.notify()

    def _expire_jobs(self) -> None:
        retry_backoff = 1.0
        while True:
            with self._expiry_changed:
                live = [s for s in self._running.values() if s.expires_at and not s.exited]
                if not live:
                    self._expiry_thread = None
                    return
                remaining = min(s.expires_at for s in live) - time.time()
                if remaining > 0:
                    retry_backoff = 1.0
                    self._expiry_changed.wait(min(remaining, 60))
                    continue
                due = [s for s in live if s.expires_at <= time.time()]
            for session in due:
                try:
                    with owner_home_scope(session) as owned:
                        self._kill_session(session, "max_lifetime", consume_output=False, owned=owned)
                except Exception:
                    logger.warning("Could not expire process %s", session.id, exc_info=True)
            with self._expiry_changed:
                if any(not s.exited for s in due):
                    self._expiry_changed.wait(retry_backoff)
                    retry_backoff = min(retry_backoff * 2.0, 60.0)
                else:
                    retry_backoff = 1.0

    def _take_handoff_group(self, session: Any, proc: subprocess.Popen) -> None:
        """A foreground command that yields to background hands its supervised group over with the
        pipe (LocalEnvironment._run_bash): the job keeps it, unless jobs here must outlive us.
        The transient scope the spawn used always travels with it (#70716): without the unit a later
        `process kill` / checkpoint recovery has nothing to stop, and a double-forked descendant
        survives inside that cgroup."""
        session.systemd_unit = getattr(proc, "_hermes_scope_unit", "") or ""
        owned_pgid, proc._hermes_owned_pgid = getattr(proc, "_hermes_owned_pgid", None), None
        if owned_pgid is not None and self._owns_job(session.persist_on_release):
            session._owned_pgid = owned_pgid
        elif owned_pgid is not None:
            release_process_groups([owned_pgid])

    def _return_handoff_group(self, session: Any, proc: subprocess.Popen, owned_pgid: Any) -> None:
        """The handoff failed (the reader could not start): the foreground wait resumes and must own
        the group again, covered by the supervisor, so its own completion releases it."""
        with self._owned_pgid_lock:
            session._owned_pgid = None
        if owned_pgid is not None:
            own_process_groups([owned_pgid])  # re-covers a group the gateway path released
            proc._hermes_owned_pgid = owned_pgid

    def _release_job_group(self, session: Any) -> None:
        """The job's own process exited or was killed: stop covering its group. What it left behind on
        purpose (`server &`) is no longer this job's, exactly as before."""
        with self._owned_pgid_lock:
            owned_pgid, session._owned_pgid = session._owned_pgid, None
        if owned_pgid is not None:
            release_process_groups([owned_pgid])

    def _reap_untracked(self, session: Any, proc: subprocess.Popen) -> None:
        """Post-Popen setup failed: kill the orphaned subprocess (and any setsid
        descendants) so nothing leaks untracked."""

        with suppress(Exception):
            if session.systemd_unit:
                # Scope teardown is the authoritative cleanup for the worker cgroup;
                # the systemd-run wrapper PID is terminated below as fallback.
                _stop_systemd_unit(session.systemd_unit)
            # _terminate_host_pid revalidates the kernel start time captured at
            # spawn before signalling: pgid == pid would only prove the pid leads a
            # group, and a reaped child can be recycled onto an unrelated leader.
            self._terminate_host_pid(proc.pid, session.host_start_time)
        with suppress(Exception):
            proc.wait(timeout=5)
        self._release_job_group(session)
