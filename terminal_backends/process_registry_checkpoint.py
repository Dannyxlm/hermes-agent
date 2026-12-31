"""Running-process checkpoint persistence and PID-safe recovery."""

import json
import logging
import os
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent.redact import redact_sensitive_text
from gateway.systemd_scope import _stop_systemd_unit
from hermes_cli.profiles import get_profile_dir
from hermes_constants import get_hermes_home
from terminal_backends.process_registry_output_log import adoptable_log
from terminal_backends.process_registry_results import _RESULT_FIELDS, save_completed_record
from terminal_backends.teardown_scope import profile_home_scope
from tools.process_registry_delivery import notification_state

logger = logging.getLogger("terminal_backends.process_registry")


class ProcessCheckpointMixin:
    #: Entries of a profile that could not be loaded, or whose result could not be filed: written back with every
    #: checkpoint, for the next boot to try again.
    _deferred_entries: dict[str, dict[str, Any]]
    #: Homes whose checkpoint was read to its end here. In any other, a process that seems gone may not have been looked for.
    recovered_homes: set[Path]
    _finished: dict

    def _detached_host_fate(self, pid: Optional[int], expected_start: Optional[int]) -> str:
        """Subclass supplies the live PID decision. See ProcessRegistry."""
        raise NotImplementedError

    # ----- Checkpoint (crash recovery) -----

    def _write_checkpoint(self, extra_entries: Optional[list[dict[str, Any]]] = None):
        """Write running process metadata to the checkpoint file atomically."""
        from terminal_backends.process_registry import _checkpoint_path, _CHECKPOINT_FIELDS
        from terminal_backends.hosted_scope import hosted_scope

        # A hosted caller only changes its own agent's records, which are never persisted here, so
        # it has no host change to write: it neither takes the lock nor rewrites this host's file.
        if hosted_scope() is not None:
            return
        from agent.runtime_session_store import is_worker_process
        # Every interpreter on the home writes this file; ``hermes update --force`` sweeps only what
        # the gateway it killed owns (update_cmd_force_stop): a managed worker's jobs are its owner's.
        owner_pid = os.getppid() if is_worker_process() else os.getpid()  # windows-footgun: ok — getppid exists on Windows
        try:
            with self._lock:
                entries = []
                filing = [s for s in self._finished.values() if s._filing_result and not s._result_persistence_error]
                for s in (*(r for r in self._running.values() if not r.exited), *filing):
                    # A hosted agent's process is not this host's to persist: its record (command,
                    # cwd, owner) stays in memory, whoever triggers the write (scoped or not).
                    if s.sandbox_key:
                        continue
                    # Backfill the start time so recovery can detect PID recycling
                    # even for sessions spawned before this field existed.
                    if s.host_start_time is None and s.pid_scope == "host" and s.pid:
                        s.host_start_time = self._safe_host_start_time(s.pid)
                    entry = {"session_id": s.id, **{f: getattr(s, f) for f in _CHECKPOINT_FIELDS}}
                    # Redact inline credentials before persisting (~/.hermes/processes.json).
                    # Recovery uses command only for display (adoption re-validates the
                    # PID, never re-runs it), so masking is lossless.
                    # See #77484.
                    entry["command"] = redact_sensitive_text(s.command, code_file=True)
                    entry["owner_task_id"] = s.owner_task_id or s.task_id
                    entry["owner_pid"] = owner_pid
                    entries.append(entry)
                tracked_ids = {item.get("session_id") for item in entries}
                entries.extend(item for item in (*(extra_entries or ()), *self._deferred_entries.values())
                               if item.get("session_id") not in tracked_ids)
                from terminal_backends.process_registry_results import failed_result_checkpoint
                failed = [s for s in self._finished.values() if s._result_persistence_error]
                entries.extend(filter(None, map(failed_result_checkpoint, failed)))
                known = {*self._running, *self._finished,
                         *(item.get("session_id") for item in entries)}
            from hermes_cli.active_sessions import _FileLock
            from utils import atomic_json_write
            path = _checkpoint_path()
            # Every interpreter of the profile (owner, each managed worker) rewrites this file from
            # its own table; a worker's output-log handoff is its only path to the next one, so a
            # writer keeps the handoffs it does not track (read-merge-write under one file lock).
            with _FileLock(path.with_name(path.name + ".lock")):
                entries.extend(self._foreign_handoffs(path, known))
                atomic_json_write(path, entries)
        except Exception as e:
            logger.debug("Failed to write checkpoint file: %s", e, exc_info=True)

    def deferred_ids(self) -> set[str]:
        """Processes the last gateway left whose recovery here is put off: nothing is known about them yet."""
        return set(self._deferred_entries)

    def _foreign_handoffs(self, path, known) -> list[dict[str, Any]]:
        """On-disk worker handoffs this registry never tracked whose log still decides an outcome:
        the process is alive (same start time) or its recorded exit is waiting to be read."""
        from pathlib import Path
        from terminal_backends.process_registry_output_log import _exit_path, adoptable_log
        try:
            on_disk = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return []
        return [entry for entry in on_disk if isinstance(entry, dict) and entry.get("session_id") not in known
                and ('completed_result' in entry or (
                    (log := adoptable_log(entry.get("output_log"))) and Path(log).exists()
                    and (_exit_path(log).exists() or self._detached_host_fate(
                        entry.get("pid"), entry.get("host_start_time")) == "running")))]

    def recover_from_checkpoint(self) -> int:
        """On gateway startup, probe PIDs from the checkpoint file; returns how many
        were recovered as detached sessions."""
        from terminal_backends.process_registry import _checkpoint_path  # health: allow PLC0415 -- it imports this module at its top

        # This host adopts what a crashed predecessor left running, so the jobs it starts must
        # survive its own crash for the next one: they stay out of the owner-death supervisor.
        self._jobs_outlive_host = True
        checkpoint_path = _checkpoint_path()
        if not checkpoint_path.exists():
            self.recovered_homes.add(get_hermes_home().resolve())
            return 0
        try:
            entries = json.loads(checkpoint_path.read_text(encoding="utf-8-sig"))
        except Exception:
            return 0
        recovered = 0
        unresolved_scope_entries: list[dict[str, Any]] = []
        for entry in entries:
            session_id = entry.get("session_id")
            # The registry is process-global, so every profile's checkpoint carries every live process; a multiplexer
            # recovering several homes must adopt each session once, whichever file named it first.
            with self._lock:
                if session_id in self._running or session_id in self._finished:
                    continue
            # Its result, its reader and its later completion belong with the profile that started it.
            with profile_home_scope(_entry_home(entry)) as owned:
                if owned:
                    self._deferred_entries.pop(session_id, None)
                    recovered += self._recover_entry(entry, unresolved_scope_entries)
                else:
                    logger.warning("Not recovering session %s yet: the config of its profile is unavailable", session_id)
                    self._deferred_entries[session_id] = entry
        self._write_checkpoint(extra_entries=unresolved_scope_entries)
        self.recovered_homes.add(get_hermes_home().resolve())
        return recovered

    def _recover_entry(self, entry: dict[str, Any], unresolved: list[dict[str, Any]]) -> bool:
        """Take one checkpoint entry back, in its owner's scope. True when it runs on as a detached session."""
        if 'completed_result' in entry:
            self._recover_result(entry)
            return False  # Never probe or re-adopt a positively finished process's PID.
        if notification_state({"type": "completion", "session_id": entry.get("session_id"),
                               "started_at": entry.get("started_at"),
                               "session_key": entry.get("session_key", ""),
                               "parent_session_id": entry.get("parent_session_id", "")}):
            return False  # The result already committed; never re-adopt its old running checkpoint.
        pid, pid_scope = entry.get("pid"), entry.get("pid_scope", "host")
        if not pid:
            return False
        if pid_scope != "host":  # in-sandbox PIDs mean nothing once the env handle is gone
            logger.info(
                "Skipping recovery for non-host process: %s (pid=%s, scope=%s)",
                entry.get("command", "unknown")[:60], pid, pid_scope)
            return False
        # Alive and still ours: re-attach. A start-time probe that cannot
        # be read is not proof the PID was reused — dropping it would leave
        # a live child unsupervised, and marking it exited would invent a
        # completion. A positive mismatch means the number was recycled:
        # do not adopt it and do not signal it.
        fate = self._detached_host_fate(pid, entry.get("host_start_time"))
        # A worker spawn's output log and recorded exit outlive both the spawner and the PID,
        # so its reader decides the outcome (a recycled PID is never signalled: fate != running).
        log = adoptable_log(entry.get("output_log"))
        if log:
            fate = "running"
        if fate == "reused":
            logger.info(
                "Not recovering session %s: pid %d is alive but its "
                "start time no longer matches — PID was recycled onto "
                "an unrelated process; refusing to adopt or signal it.",
                entry.get("session_id", "?"), pid)
            return False
        if fate != "running":
            systemd_unit = entry.get("systemd_unit", "")
            if systemd_unit and not _stop_systemd_unit(systemd_unit):
                logger.warning(
                    "Could not reap persisted scope %s for dead wrapper pid %s; "
                    "retaining checkpoint entry for the next startup",
                    systemd_unit, pid)
                unresolved.append(entry)
            return False
        self._adopt_detached(entry, log)
        return True

    def _recover_result(self, entry: dict[str, Any]) -> None:
        """File a result its own gateway could not. One that still cannot be filed is kept for the next boot."""
        from terminal_backends.process_registry import ProcessSession  # health: allow PLC0415 -- it imports this module at its top
        record = entry['completed_result']
        try:
            save_completed_record(record)
        except (OSError, ValueError, RuntimeError):
            logger.warning('Could not recover completed result %s', entry.get('session_id'), exc_info=True)
            self._deferred_entries[entry.get('session_id')] = entry
            return
        session = ProcessSession(**{k: record[k] for k in _RESULT_FIELDS if k in record},
                                 exited=True, output_buffer=record['output'])
        session._completion_event.set()
        with self._lock:
            self._finished[session.id] = session

    def _adopt_detached(self, entry: dict[str, Any], log) -> None:
        """detached: no Popen handle, but can report status + kill; a worker spawn's output *log*
        (and recorded exit) outlives its spawner, so tail it from the start."""
        from terminal_backends.process_registry import (  # health: allow PLC0415 -- it imports this module at its top
            _CHECKPOINT_DEFAULTS, _CHECKPOINT_FIELDS, _WATCHER_ROUTE_KEYS, ProcessSession)
        fields = {f: entry.get(f, _CHECKPOINT_DEFAULTS[f]) for f in _CHECKPOINT_FIELDS}
        fields.update(
            command=entry.get("command", "unknown"),
            owner_task_id=entry.get("owner_task_id", "") or entry.get("task_id", ""),
            started_at=entry.get("started_at", time.time()), sandbox_key=entry.get("sandbox_key", ""))
        fields["output_log"] = log
        session = ProcessSession(id=entry["session_id"], detached=True, **fields)
        if session.heartbeat_seconds > 0:
            # No heartbeat cursor is checkpointed. The reader replays the log from
            # zero, so include that recovered output in the first heartbeat too.
            session._heartbeat_total_at_last = 0
            self.arm_heartbeat(session, session.heartbeat_seconds)
        if session.output_log:
            self._track_started(session, self._log_reader_loop, f"proc-log-reader-{session.id}")
        else:
            with self._lock:
                if session.expires_at:
                    self._arm_expiry_locked()
                self._running[session.id] = session
        logger.info("Recovered detached process: %s (pid=%d)", session.command[:60], session.pid)
        # Re-enqueue watcher so gateway can resume notifications
        if session.watcher_interval > 0:
            self.pending_watchers.append({
                "session_id": session.id,
                "check_interval": session.watcher_interval,
                "session_key": session.session_key,
                **{key: getattr(session, f"watcher_{key}") for key in _WATCHER_ROUTE_KEYS},
                "notify_on_complete": session.notify_on_complete,
                "parent_session_id": session.parent_session_id,
            })


def _entry_home(entry: dict[str, Any]) -> Optional[Path]:
    """The home of the profile that started this entry's process. None, the home in effect, when it does not say (an
    older checkpoint) or that profile was deleted since."""
    record = entry.get("completed_result") or {}
    event = (record.get("notification") or {}).get("event") or {}
    home = entry.get("owner_profile_home") or event.get("_process_result_home")
    if not home and (profile := record.get("launcher_profile")):
        with suppress(ValueError):
            home = get_profile_dir(profile)
    return Path(home) if home and Path(home).is_dir() else None
