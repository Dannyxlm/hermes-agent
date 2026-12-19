"""Pre-run script outcome tracking for cron jobs.

Extracted from :mod:`cron.scheduler` so non-zero pre-run script exits propagate
as real execution failures (``last_status="error"``, ``failure_streak += 1``,
typed ``script_failed`` cause) while preserving the downstream reporting turn
and independent per-target delivery outcomes.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Optional

from cron.scheduler_failure_copy import script_failure_summary

logger = logging.getLogger("cron.scheduler")

PRERUN_FAILURE_CAUSE = "script_failed"
PRERUN_ERROR_PREFIX = f"{PRERUN_FAILURE_CAUSE}:"
_PRERUN_FAILURE_JOB_KEY = "_prerun_failure"
_EXIT_CODE_RE = re.compile(r"^Script exited with code (-?\d+)\b")


@dataclass(frozen=True)
class PreRunFailure:
    """Typed cause captured when a cron job's pre-run script exits non-zero or fails."""

    cause: str
    exit_code: Optional[int]
    summary: str
    error: str


def parse_exit_code(script_output: str) -> Optional[int]:
    """Extract the integer exit code from ``_run_job_script`` failure text, or None."""
    match = _EXIT_CODE_RE.match((script_output or "").strip())
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def build_prerun_failure(script_output: str) -> PreRunFailure:
    """Build a redacted, typed :class:`PreRunFailure` from raw script failure output."""
    exit_code = parse_exit_code(script_output)
    summary = script_failure_summary(script_output)
    if exit_code is not None and f"code {exit_code}" not in summary and f"exit {exit_code}" not in summary:
        error = f"{PRERUN_ERROR_PREFIX} (exit {exit_code}) {summary}"
    else:
        error = f"{PRERUN_ERROR_PREFIX} {summary}"
    return PreRunFailure(cause=PRERUN_FAILURE_CAUSE, exit_code=exit_code, summary=summary, error=error)


def record_prerun_failure(job: dict[str, Any], script_output: str) -> PreRunFailure:
    """Attach the transient JSON-safe pre-run failure record to *job* for this execution."""
    existing = get_prerun_failure(job)
    if existing is not None:
        return existing
    failure = build_prerun_failure(script_output)
    job[_PRERUN_FAILURE_JOB_KEY] = {
        "cause": failure.cause,
        "exit_code": failure.exit_code,
        "summary": failure.summary,
        "error": failure.error,
    }
    return failure


def clear_prerun_failure(job: dict[str, Any]) -> None:
    """Remove any transient pre-run failure marker from *job*."""
    job.pop(_PRERUN_FAILURE_JOB_KEY, None)


def get_prerun_failure(job: dict[str, Any]) -> Optional[PreRunFailure]:
    """Return the transient :class:`PreRunFailure` recorded on *job*, if any."""
    value = job.get(_PRERUN_FAILURE_JOB_KEY)
    if isinstance(value, PreRunFailure):
        return value
    if isinstance(value, dict) and isinstance(value.get("error"), str):
        return PreRunFailure(
            cause=str(value.get("cause") or PRERUN_FAILURE_CAUSE),
            exit_code=value.get("exit_code") if isinstance(value.get("exit_code"), int) else None,
            summary=str(value.get("summary") or value["error"]),
            error=value["error"],
        )
    return None


def is_prerun_script_error(error: Optional[str]) -> bool:
    """True when *error* is a typed pre-run script failure error string."""
    return isinstance(error, str) and error.startswith(PRERUN_ERROR_PREFIX)


def run_prerun_script_gate(
    job: dict[str, Any],
    *,
    job_id: str,
    job_name: str,
    cancel_event: Any,
    run_script: Callable[..., tuple[bool, str]],
    resolve_workdir: Callable[[dict[str, Any], str], Optional[str]],
    parse_wake_gate: Callable[[str], bool],
    note_skipped: Callable[[dict[str, Any]], None],
    now_str: Callable[[], str],
    silent_marker: str,
) -> tuple[Optional[tuple[bool, str, str, Optional[str]]], Optional[tuple[bool, str]]]:
    """Run *job*'s pre-run script once, enforce the wake-gate, and record any failure.

    Returns ``(early_return, prerun_script)``. When the script fails, records the
    typed :class:`PreRunFailure` on *job* and returns ``(None, (False, output))``
    so the downstream agent reporting turn still runs.
    """
    clear_prerun_failure(job)
    script_path = job.get("script")
    if not script_path:
        return None, None
    prerun_script = run_script(
        job,
        script_path,
        workdir=resolve_workdir(job, job_id),
        cancel_event=cancel_event,
    )
    ran_ok, script_output = prerun_script
    if not ran_ok:
        record_prerun_failure(job, script_output)
        return None, prerun_script
    if not parse_wake_gate(script_output):
        logger.info("Job '%s' (ID: %s): wakeAgent=false, skipping agent run", job_name, job_id)
        note_skipped(job)
        silent_doc = (
            f"# Cron Job: {job_name}\n\n"
            f"**Job ID:** {job_id}\n"
            f"**Run Time:** {now_str()}\n\n"
            "Script gate returned `wakeAgent=false` — agent skipped.\n"
        )
        return (True, silent_doc, silent_marker, None), prerun_script
    return None, prerun_script


def finalize_run_outcome(
    job: dict[str, Any],
    *,
    job_name: str,
    output: str,
    final_response: str,
) -> tuple[bool, str, str, Optional[str]]:
    """Propagate a recorded pre-run script failure onto a completed reporting turn."""
    failure = get_prerun_failure(job)
    clear_prerun_failure(job)
    if failure is None:
        logger.info("Job '%s' completed successfully", job_name)
        return True, output, final_response, None
    logger.warning(
        "Job '%s' completed reporting turn after pre-run script failure: %s",
        job_name, failure.error,
    )
    return False, output, final_response, failure.error


def compose_prerun_report_delivery(
    job: dict[str, Any],
    *,
    error: Optional[str],
    final_response: str,
    output_file: Any,
    upsert_incident: Callable[..., tuple[bool, Optional[str]]],
    is_silence: Callable[[str], bool],
) -> Optional[tuple[str, bool, Optional[str]]]:
    """Compose delivery for a failed pre-run script whose downstream reporting turn succeeded.

    Records a typed ``script_failed`` incident and preserves *final_response* so
    each target receives the agent's report independently. Returns ``None`` when
    the failure is not a pre-run script failure or no report text was produced.
    """
    if not is_prerun_script_error(error) or not str(final_response or "").strip():
        return None
    _incident_acked, failure_incident_id = upsert_incident(
        job, error or "", output_file=output_file, failure_type=PRERUN_FAILURE_CAUSE,
    )
    deliver_content = "" if is_silence(final_response) else final_response
    return deliver_content, False, failure_incident_id
