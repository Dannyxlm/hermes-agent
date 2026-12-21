"""One-fire run context (``cronjob(action='run', prompt=...)``) survives every handoff route.

The external-worker payload used to carry only the job, so a manual run under a managed gateway
silently ran the stored prompt without the caller's instructions.
"""
import json
from pathlib import Path

import pytest

from cron import jobs, scheduler
from cron import unreachable_retry as ur
from cron.constants import RUN_CONTEXT_UNSUPPORTED_ERROR
from cron.scheduler_prompt import _build_job_prompt
from gateway.systemd_scope import GatewayChildDispatch
from tools import cronjob_tools

CONTEXT = "dry run: write to scratch only"


@pytest.fixture
def worker_prompts(monkeypatch):
    """Managed-gateway dispatch whose worker adopts and runs the real payload in this process.

    Returns the prompt each worker built; only the process boundary and the agent are replaced.
    """
    prompts = []
    real_popen = scheduler.subprocess.Popen

    class Worker:
        pid = returncode = 0

        def __init__(self, argv):
            payload = Path(argv[argv.index("--external-worker-file") + 1])
            assert scheduler._run_external_worker_payload(
                payload, Path(argv[argv.index("--ack-file") + 1]))

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    def popen(argv, *args, **kwargs):
        return Worker(argv) if "--external-worker-file" in argv else real_popen(argv, *args, **kwargs)

    def run_job(job, *, extra_prompt=None, **_kw):
        prompts.append(_build_job_prompt(job, extra_prompt=extra_prompt))
        return True, prompts[-1], "done", None

    monkeypatch.setattr(
        "gateway.systemd_scope.restart_safe_gateway_child_argv",
        lambda command, **_kw: GatewayChildDispatch("scoped", command))
    monkeypatch.setattr(scheduler.subprocess, "Popen", popen)
    monkeypatch.setattr(scheduler, "run_job", run_job)
    return prompts


def _run_inline(job_id):
    out = json.loads(cronjob_tools.cronjob(action="run", job_id=job_id, prompt=CONTEXT))
    assert out["job"]["execution_success"] is True, out


def _run_background(job_id, monkeypatch):
    def dispatch(*, runner, **_kw):
        runner()
        return {"status": "dispatched", "delegation_id": "d1"}

    monkeypatch.setattr("agent.subagents.background.dispatch_async_delegation", dispatch)
    monkeypatch.setattr(cronjob_tools, "_background_session_key", lambda _sid: "chat")
    out = json.loads(cronjob_tools.cronjob(action="run", job_id=job_id, prompt=CONTEXT))
    assert out["job"]["execution_mode"] == "background", out


def _run_event(job_id):
    assert cronjob_tools.execute_job_for_event(job_id, CONTEXT)["success"] is True


def _run_queued(job_id):
    """``trigger_job``: the API server, a relay-forwarded run and a primary-routed run."""
    jobs.trigger_job(job_id, extra_prompt=CONTEXT)
    assert scheduler.run_one_job(jobs.claim_job_for_fire(job_id, return_job=True)) is True


@pytest.mark.parametrize("route", ["inline", "background", "event", "queued"])
def test_run_context_reaches_the_external_worker_for_one_fire(route, worker_prompts, monkeypatch):
    job_id = jobs.create_job(prompt="weekly draft", schedule="0 9 * * *", deliver="local")["id"]
    if route == "background":
        _run_background(job_id, monkeypatch)
    else:
        {"inline": _run_inline, "event": _run_event, "queued": _run_queued}[route](job_id)

    assert len(worker_prompts) == 1
    assert f"## Run Context\n{CONTEXT}" in worker_prompts[0]
    assert CONTEXT not in json.dumps(jobs.get_job(job_id))

    assert scheduler.run_one_job(jobs.claim_job_for_fire(job_id, return_job=True)) is True
    assert len(worker_prompts) == 2
    assert "weekly draft" in worker_prompts[1]
    assert "Run Context" not in worker_prompts[1]


def test_script_only_job_refuses_run_context(monkeypatch):
    """No agent turn reads the context, so the run is refused instead of ignoring it."""
    job = {"id": "job-1", "name": "script", "no_agent": True, "script": "s.sh"}
    monkeypatch.setattr(cronjob_tools, "resolve_job_ref", lambda _ref: dict(job))
    monkeypatch.setattr(jobs, "resolve_job_ref", lambda _ref: dict(job))
    monkeypatch.setattr(
        cronjob_tools, "claim_job_for_fire", lambda *_a, **_kw: pytest.fail("job was claimed"))
    monkeypatch.setattr(jobs, "update_job", lambda *_a, **_kw: pytest.fail("job was queued"))

    out = json.loads(cronjob_tools.cronjob(action="run", job_id="job-1", prompt=CONTEXT))
    assert out["success"] is False
    assert out["error"] == RUN_CONTEXT_UNSUPPORTED_ERROR
    with pytest.raises(ValueError, match="run prompt would be ignored"):
        jobs.trigger_job("job-1", extra_prompt=CONTEXT)


def test_run_with_context_is_never_rerun_automatically():
    """A ladder re-run has no context left to pass, so it would run the base prompt instead."""
    busy = {"failed": True, "failure_reason": "session_persistence_failed:locked"}
    exc = RuntimeError("session storage was busy")
    assert ur.flag_transient_retry_failure({}, exc, None, busy) == ur.STORAGE_BUSY_CAUSE
    job = {}
    assert ur.flag_transient_retry_failure(job, exc, None, busy, extra_prompt=CONTEXT) is None
    assert job == {}
