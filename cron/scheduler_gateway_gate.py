"""Headless tick gate: agent jobs need a live gateway; a headless tick never starts one.

``run_canonical_job`` reaches the owner through ``connect_gateway`` → ``ensure_gateway_runtime``,
which spawns an unmanaged daemon when nothing owns the profile. That is right for an interactive
caller (``hermes cron run``) and wrong for ``hermes cron tick`` from a system crontab: every tick
would leave a stray gateway behind. Headless surfaces refuse rather than spawn (same policy as
approvals), so a headless tick skips its agent jobs while the gateway is down and lets them fire
on the next tick once it is up — no run is recorded and the due instant does not move. The
in-process ticker never reaches this gate: it runs inside the gateway by definition.

"Down" is every outcome but ``ready``: a gateway still ``starting`` (or draining, or one whose
control socket does not answer) would otherwise send the tick into ``ensure_gateway_runtime``'s
30 s wait and book the deadline as a FAILED run, consuming the slot — the crontab minute is the
budget, and a slot lost to a restart window is a missed fire, not a job failure.
"""
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

GATEWAY_DOWN_HINT = (
    "the gateway is not running, so agent jobs cannot fire; they run at the next tick once it is "
    "up. Start it with `hermes gateway start` (or `hermes gateway install` for a service)."
)
# A crontab tick has a minute; a gateway still starting answers within a few seconds or not at all.
_HEADLESS_PROBE_TIMEOUT_S = 5.0
# Fast loopback socket probe for the standalone cron daemon and pre-dispatch drain gate.
_DRAIN_PROBE_TIMEOUT_S = 2.0


def _in_process_owner_draining(home: Path) -> bool | None:
    """When this process owns *home*'s gateway, return whether it is draining (avoiding socket I/O);
    return ``None`` when no in-process owner serves *home*."""
    from gateway.session_cron import owner_for_home

    owner = owner_for_home(home)
    if owner is None:
        return None
    authority = owner[0]
    runner = getattr(authority, "runner", None)
    return bool(
        getattr(authority, "retiring", False)
        or getattr(runner, "_draining", False)
        or getattr(runner, "_external_drain_active", False)
    )


def gateway_draining_or_restarting(
    home: str | Path, *, timeout: float = _DRAIN_PROBE_TIMEOUT_S,
) -> str | None:
    """Return a short reason when *home*'s gateway is actively draining or restarting, else ``None``.

    Returns ``None`` when the gateway is ``ready``, ``absent`` (no gateway running — never wedge
    standalone cron or ``no_agent`` setups), or an explicit remote ``HERMES_TUI_GATEWAY_URL`` is
    configured. Covers both external ``.drain_request.json`` markers and live control-socket
    ``draining``/``starting`` states (SIGTERM, ``hermes gateway restart``, release cutovers)."""
    if os.environ.get("HERMES_TUI_GATEWAY_URL", "").strip():
        return None
    resolved = Path(home).expanduser().resolve()
    try:
        from gateway.drain_control import drain_requested

        if drain_requested(home=resolved):
            return "draining (drain_requested)"
    except Exception as exc:  # health: allow BLE001 -- unreadable drain marker must not wedge cron
        logger.debug("Drain marker check failed for %s: %s", resolved, exc)
    try:
        in_process = _in_process_owner_draining(resolved)
        if in_process is not None:
            return "draining" if in_process else None
    except Exception as exc:  # health: allow BLE001 -- owner lookup failure falls through to socket probe
        logger.debug("In-process owner check failed for %s: %s", resolved, exc)
    try:
        from hermes_cli.gateway_owner_restart import _TRANSIENT_OWNER_STATES
        from hermes_cli.gateway_runtime import discover_gateway_endpoint

        observed = discover_gateway_endpoint(resolved, timeout=timeout)
    except Exception:  # health: allow BLE001 -- probe failure must not wedge cron dispatch
        return None
    if observed.state in _TRANSIENT_OWNER_STATES:
        return observed.state + (f" ({observed.reason_code})" if observed.reason_code else "")
    return None


def _gateway_unavailable(home) -> str | None:
    """Why a headless tick must hold its agent jobs, or None when a ready owner serves *home*.
    Everything short of ``ready`` — absent (``ensure`` would spawn), starting/draining (``ensure``
    would wait a whole deadline then fail the run), inaccessible/incompatible (no owner answers) —
    is held, never booked as a run."""
    from hermes_cli.gateway_owner_restart import _TRANSIENT_OWNER_STATES
    from hermes_cli.gateway_runtime import discover_gateway_endpoint

    if os.environ.get("HERMES_TUI_GATEWAY_URL", "").strip():
        return None  # explicit remote gateway: connect_gateway never spawns for it
    observed = discover_gateway_endpoint(home, timeout=_HEADLESS_PROBE_TIMEOUT_S)
    if observed.state == "ready":
        return None
    if observed.state in _TRANSIENT_OWNER_STATES:
        _record_drain_hold()
    if observed.state == "absent":
        return GATEWAY_DOWN_HINT
    reason = observed.state + (f" ({observed.reason_code})" if observed.reason_code else "")
    return (f"the gateway is {reason}, so agent jobs cannot fire; they run at the next tick once it "
            "is ready. Check it with `hermes gateway status`.")


def _record_drain_hold() -> None:
    """Record a dispatch hold against the active cron store so one-shots due during a drain
    keep their grace window across the restart."""
    from cron.dispatch_hold import note_held
    from cron.jobs import _hermes_now

    note_held(now=_hermes_now().timestamp())


def _note_fire_refused(job_ids, detail: str) -> None:
    """Stamp ``last_fire_error`` (shown by ``hermes cron list``) and drop the dispatch marks the
    due scan just wrote: the slot was never handed over, so nothing must "restore" or "reclaim" it."""
    from cron.jobs import _hermes_now, _jobs_lock, load_jobs, save_jobs

    ids = set(job_ids)
    with _jobs_lock():
        jobs = load_jobs()
        for job in jobs:
            if job["id"] not in ids:
                continue
            job["last_fire_error"] = {"at": _hermes_now().isoformat(), "detail": detail[:500]}
            job.pop("pending_slot", None)
            if job.get("run_claim") is not None:
                job["run_claim"] = None
        save_jobs(jobs)


def gateway_drain_before_due_scan() -> str | None:
    """Probe whether the active profile's gateway is draining or restarting BEFORE ``get_due_jobs``.

    Running before the due scan ensures agent jobs are neither fast-forwarded past grace nor
    retired as missed one-shots, while ``no_agent`` script jobs still scan and fire normally.
    Stamps ``dispatch_held.json`` via ``_record_drain_hold()`` so one-shots due during the drain
    preserve their grace window across the restart."""
    from hermes_constants import get_hermes_home

    home = get_hermes_home().resolve()
    reason = gateway_draining_or_restarting(home)
    if reason is None:
        return None
    _record_drain_hold()
    logger.info(
        "Cron tick for %s deferring agent jobs before due scan while gateway is %s",
        home, reason)
    return reason


def refuse_agent_jobs_without_gateway(due_jobs: list) -> list:
    """Return the due jobs a headless tick may dispatch; agent jobs are held back (skipped, not
    failed) when no ready gateway serves this home. Logs once per tick, not once per job."""
    from hermes_constants import get_hermes_home

    agent_jobs = [job for job in due_jobs if not job.get("no_agent")]
    if not agent_jobs:
        return due_jobs
    home = get_hermes_home().resolve()
    hint = _gateway_unavailable(home)
    if hint is None:
        return due_jobs
    ids = [str(job["id"]) for job in agent_jobs]
    _note_fire_refused(ids, f"Skipped: {hint}")
    logger.warning(
        "Cron tick for %s skipped %d agent job(s) (%s): %s",
        home, len(ids), ", ".join(ids), hint)
    return [job for job in due_jobs if job.get("no_agent")]
