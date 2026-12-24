"""Bounded, profile-local receipts for completed terminal processes.

Receipts are read through process_manage, never adopted as live PIDs. New receipts
also retain explicit completion obligations; legacy ambiguous history is not replayed. Each producer writes its own file so independent one-shot
parents cannot overwrite each other's results in the running-PID checkpoint.
"""

import json
import logging
import re
import time
from hermes_dir_acl import make_user_dir

from hermes_constants import get_hermes_home
from persistence import STORE_FAILURES
from utils import atomic_json_write
from utils.text import strip_ansi

logger = logging.getLogger("terminal_backends.process_registry")

#: ``_result_persistence_error`` of a result whose owner's config could not be loaded to file it.
OWNER_UNAVAILABLE = "OwnerProfileUnavailable"
RESULT_RETENTION_SECONDS = 7 * 24 * 60 * 60
MAX_RETAINED_RESULTS = 64
_RESULT_FIELDS = (
    "id", "command", "cwd", "task_id", "owner_task_id", "session_key",
    "parent_session_id", "started_at", "exit_code", "completion_reason",
    "termination_source", "notify_on_complete",
    "launch_id", "launcher_session_id", "launcher_profile", "title", "batch_id", "batch_name",
)


def output_tail(session, n: int) -> str:
    """Last *n* chars of a session's output with ANSI sequences stripped. The buffer is masked as it
    fills (``ProcessSession._append_locked``), so this cut cannot split a registered secret."""
    return strip_ansi(session.output_buffer[-n:])


def _result_paths():
    """Prune by completion time, not start time (jobs can take days)."""
    directory = get_hermes_home() / "logs" / "process-results"
    if not directory.exists():
        return []
    from hermes_cli.active_sessions import _FileLock
    with _FileLock(directory.with_suffix(".lock")):
        return _retained_paths(directory, time.time() - RESULT_RETENTION_SECONDS)


def _retained_paths(directory, cutoff):
    retained = []
    obligations = []
    for path in directory.glob("proc_*.json"):
        try:
            modified = path.stat().st_mtime
            record = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(record, dict):
                continue
            notification = record.get("notification") or {}
            if not isinstance(notification, dict):
                continue
            from tools.process_registry_delivery import uncertain_legacy_notification
            if (notification.get("status") in {"pending", "unknown"}
                    and not uncertain_legacy_notification(notification)):
                obligations.append(path)
                continue
            if modified < cutoff:
                path.unlink(missing_ok=True)
            else:
                retained.append((modified, path))
        except (FileNotFoundError, ValueError):
            continue  # Another producer pruned it, or an unreadable receipt needs inspection.
    retained.sort(key=lambda item: (item[0], item[1].name), reverse=True)
    for _, path in retained[MAX_RETAINED_RESULTS:]:
        path.unlink(missing_ok=True)
    return obligations + [path for _, path in retained[:MAX_RETAINED_RESULTS]]


def completed_result_record(session):
    """Snapshot a local completion; hosted output stays in the live registry only."""
    if session.sandbox_key:
        return None
    from agent.redact import redact_sensitive_text, redact_terminal_output
    from terminal_backends.process_registry import MAX_OUTPUT_CHARS

    with session._lock:
        record = {key: getattr(session, key) for key in _RESULT_FIELDS}
        record["output"] = session.output_buffer[-MAX_OUTPUT_CHARS:]
    # Live-output opt-out must not persist raw credentials in durable receipts.
    record["output"] = redact_terminal_output(record["output"], record["command"], force=True)
    record["command"] = redact_sensitive_text(record["command"], code_file=True, force=True)
    if session.notify_on_complete:
        from tools.process_registry_delivery import new_notification
        record['notification'] = new_notification(session)
    return record


def save_completed_result(session) -> None:
    if session.sandbox_key:
        return
    from tools.process_launches import finish_process_launch
    finish_process_launch(session)
    save_completed_record(completed_result_record(session))
    session._result_persistence_error = ''


def retain_completed_result(session):
    """Storage failure is not process liveness; the existing checkpoint keeps its snapshot."""
    from terminal_backends.process_registry import save_completed_result
    try:
        save_completed_result(session)
    except (OSError, ValueError, RuntimeError) as exc:
        session._result_persistence_error = type(exc).__name__
        logger.warning('Completed process %s has no durable result (%s)',
                       session.id, type(exc).__name__, exc_info=True)


def save_completed_record(record):
    """Commit either a live result or the exact failed-write snapshot from the checkpoint."""
    directory = get_hermes_home() / "logs" / "process-results"
    try:
        from hermes_constants import assert_named_profile_home_live
        assert_named_profile_home_live(directory)
        make_user_dir(directory, mode=0o700, parents=True, exist_ok=True)
        from hermes_cli.active_sessions import _FileLock
        from tools.process_registry_delivery import result_path
        path = result_path(record['id'])
        with _FileLock(directory.with_suffix(".lock")):
            previous = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
            notification = record.get('notification') or {}
            consumed = notification.get('status') == 'terminal' and notification.get('reason') == 'consumed'
            if consumed and previous and previous.get('started_at') != record['started_at']:
                return  # A stale reader cannot consume a replacement process with the same id.
            if previous.get("started_at") == record['started_at'] and "notification" in previous:
                from tools.process_registry_delivery import _matches
                stored = previous['notification']
                if consumed and not _matches(stored, notification['event']):
                    return
                record["notification"] = ({**stored, 'status': 'terminal', 'reason': 'consumed'}
                    if consumed and stored.get('status') in {'pending', 'unknown'} else stored)
            atomic_json_write(path, record, mode=0o600)
        try:
            _result_paths()
        except (OSError, ValueError, RuntimeError):
            logger.warning('Could not prune completed process history', exc_info=True)
    except OSError:
        # Preserve live delivery on disk failure, but never silently claim durability.
        logger.warning("Could not retain completed process result %s", record['id'], exc_info=True)
        raise


def failed_result_checkpoint(session):
    """Once live delivery is possible, a restart cannot prove that it did not happen."""
    record = completed_result_record(session)
    return {'session_id': session.id, 'completed_result': record,
            'completion_persistence_error': session._result_persistence_error}


def _owns_result(owner: str, parent: str | None) -> bool:
    if not parent:
        return False
    if owner == parent:
        return True
    from persistence_assembly import open_persistence_reader, profile_scope

    # Pure lineage read on the hot path of every retained-result load; a writable open here
    # was one more writer handle per call inside the gateway (#100896).
    with open_persistence_reader(profile_scope().profile_dir) as persistence:
        return persistence.lineage.tip(parent) == owner


def load_completed_results(prefix: str = "") -> dict:
    """Restore read-only snapshots; no process handles, watchers, or queue events."""
    from terminal_backends.process_registry import ProcessSession

    from gateway.session_context import get_session_env
    from terminal_backends.hosted_scope import hosted_scope

    owner = get_session_env("HERMES_SESSION_ID", "")
    # A hosted agent's processes leave no receipt here and it sees no local one: never read or prune them.
    if not owner or hosted_scope() is not None:
        return {}
    results = {}
    try:
        paths = _result_paths()
    except OSError:
        logger.warning("Could not read retained process results", exc_info=True)
        return results
    for path in paths:
        if not path.stem.startswith(prefix):
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8-sig"))
            if record["id"] != path.stem or not re.fullmatch(r"proc_[\w]+", record["id"]):
                continue
            if not _owns_result(owner, record.get("parent_session_id")):
                continue
            session = ProcessSession(
                **{key: record[key] for key in _RESULT_FIELDS if key in record},
                # Receipts written before processes carried a sandbox are local.
                sandbox_key=record.get("sandbox_key", ""), exited=True, output_buffer=record["output"],
            )
            session._completion_event.set()
            results[session.id] = session
        except (OSError, ValueError, KeyError, TypeError, *STORE_FAILURES):
            logger.debug("Skipping unreadable process result %s", path.name, exc_info=True)
    return results
