"""Pre-run script output survives a gateway restart that lands between the script and its admission.

The script may consume its trigger, so a re-run finds nothing to do: the output an owner never admitted
is forwarded by the job's next fire, submitted once, and never lost behind a quiet "ok".
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest

import cron.jobs as jobs_mod
import cron.scheduler as sched
import cron.unreachable_retry as ur
from cron import dispatch_hold, executions, incidents, scheduler_authority, scheduler_pregate
from gateway import drain_control, session_cron
from hermes_cli import gateway_client, gateway_runtime
from hermes_cli.gateway_client import GatewayRPCError
from hermes_cli.gateway_runtime import GatewayDiscovery


class Gateway:
    """An owner in another process: ``refuse`` is what ``cron.submit`` raises, None admits the run."""

    def __init__(self):
        self.refuse = None
        self.admitted = []

    async def rpc(self, op, **params):
        if op == "cron.recover":
            answer = {"status": "missing", "result": None}
            marker = scheduler_authority.journal_path(params["job_id"], params["request_id"]).with_suffix(".pregate")
            if marker.exists():
                answer["consumes_prepared"] = marker.read_text(encoding="utf-8")
            return answer
        if op == "cron.submit":
            if self.refuse is not None:
                raise self.refuse
            journal = scheduler_authority.journal_path(params["job_id"], params["request_id"])
            self.admitted.append(json.loads(journal.read_text(encoding="utf-8"))["prepared"]["prerun_script"])
            return {"session_id": "s", "admission_id": "a"}
        assert op == "cron.status", op
        return {"status": "terminal", "result": [True, "doc", "agent ran", None]}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    (home / "cron").mkdir(parents=True)
    (home / "scripts").mkdir()
    (home / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    monkeypatch.setattr(executions, "EXECUTIONS_FILE", home / "cron" / "executions.db")
    monkeypatch.setattr(incidents, "EXECUTIONS_FILE", home / "cron" / "executions.db")
    monkeypatch.setattr(sched, "_hermes_home", home)
    monkeypatch.setattr(sched, "_sweep_mcp_orphans", lambda: None)
    monkeypatch.setattr(sched, "_maybe_run_worktree_maintenance", lambda: None)
    monkeypatch.setattr(drain_control, "drain_requested", lambda home=None: False)
    monkeypatch.setattr(session_cron, "owner_for_home", lambda _home: None)
    monkeypatch.setattr(gateway_runtime, "discover_gateway_endpoint", lambda _home, **_kw: GatewayDiscovery("ready"))
    sched._running_job_ids.clear()
    dispatch_hold._hold_since.clear()

    clock = {"now": datetime(2026, 12, 19, 10, 0, 0, tzinfo=UTC)}
    for module in (jobs_mod, ur, sched, incidents):
        monkeypatch.setattr(module, "_hermes_now", lambda: clock["now"])
    gateway = Gateway()

    @asynccontextmanager
    async def connect(*_a, **_kw):
        yield gateway

    monkeypatch.setattr(gateway_client, "connect_gateway", connect)
    with jobs_mod.use_cron_store(home):
        yield home, clock, gateway


def _trigger_job(home, clock):
    """A due job whose script hands over ``item-42`` once, then reports nothing to do."""
    (home / "trigger").write_text("item-42", encoding="utf-8")
    (home / "scripts" / "consume.py").write_text(
        "from pathlib import Path\n"
        "home = Path(__file__).resolve().parent.parent\n"
        "with (home / 'runs').open('a') as log: log.write('x')\n"
        "trigger = home / 'trigger'\n"
        "if trigger.exists():\n"
        "    print(trigger.read_text()); trigger.unlink()\n"
        "else:\n"
        "    print('{\"wakeAgent\": false}')\n", encoding="utf-8")
    job = jobs_mod.create_job(prompt="handle it", schedule="every 4h", name="t", script="consume.py", deliver="local")
    _make_due(job["id"], clock)
    return job["id"]


def _make_due(job_id, clock):
    stored = jobs_mod.load_jobs()
    next(j for j in stored if j["id"] == job_id)["next_run_at"] = (clock["now"] - timedelta(seconds=10)).isoformat()
    jobs_mod.save_jobs(stored)


def _tick():
    assert sched.tick(verbose=False, sync=True) == 1


def test_refused_script_output_is_forwarded_once_through_repeated_refusals(env):
    home, clock, gateway = env
    job_id = _trigger_job(home, clock)
    gateway.refuse = GatewayRPCError("runtime_draining", code=4001)
    for delay in ur.OWNER_RESTARTING_RETRY_DELAYS_SECONDS[:2]:
        _tick()
        assert jobs_mod.get_job(job_id)[ur.STATE_KEY]["cause"] == ur.OWNER_RESTARTING_CAUSE
        clock["now"] += timedelta(seconds=delay + 1)
    assert incidents.list_incidents() == []

    gateway.refuse = None
    _tick()
    assert gateway.admitted == [[True, "item-42"]]
    assert (home / "runs").read_text() == "x", "the script ran again although its output was kept"
    assert jobs_mod.get_job(job_id)["last_status"] == "ok"

    # Submitted once: the next occurrence runs the script afresh and finds nothing.
    clock["now"] += timedelta(hours=4)
    _make_due(job_id, clock)
    _tick()
    assert len(gateway.admitted) == 1 and (home / "runs").read_text() == "xx"
    assert jobs_mod.get_job(job_id)["last_status"] == "ok"


def test_unusable_output_with_nothing_new_is_a_visible_failure(env):
    """Parked output too old to forward is not submitted, and its loss is not booked as a quiet ok."""
    home, clock, gateway = env
    job_id = _trigger_job(home, clock)
    gateway.refuse = GatewayRPCError("runtime_draining", code=4001)
    _tick()
    gateway.refuse = None
    clock["now"] += timedelta(seconds=scheduler_pregate.UNADMITTED_MAX_AGE_SECONDS + 1)
    _make_due(job_id, clock)
    _tick()
    assert gateway.admitted == []
    job = jobs_mod.get_job(job_id)
    assert job["last_status"] == "error" and "never reached the agent" in job["last_error"]
    assert len(incidents.list_incidents()) == 1

    clock["now"] += timedelta(hours=4)
    _make_due(job_id, clock)
    _tick()
    assert jobs_mod.get_job(job_id)["last_status"] == "ok", "the loss is reported once"


def test_output_of_a_fire_whose_connection_died_is_parked_by_recovery_once(env, monkeypatch):
    """The gateway exits under the submit: the firer cannot tell, recovery proves nothing was admitted.
    A recovery retried after the next fire took the output must not offer it a second time."""
    home, clock, gateway = env
    job_id = _trigger_job(home, clock)
    gateway.refuse = ConnectionError("connection closed")
    job = jobs_mod.get_job(job_id)
    with pytest.raises(scheduler_authority.CronExecutionUnknown):
        sched.run_job(job, execution_id="lost")

    gateway.refuse = None
    with monkeypatch.context() as broken:
        broken.setattr(sched, "save_job_output", lambda *_a: (_ for _ in ()).throw(OSError("disk")))
        scheduler_authority.reconcile_pending()
    assert scheduler_authority.journal_path(job_id, "lost").exists(), "this recovery was meant to be retried"
    assert sched.run_job(jobs_mod.get_job(job_id), execution_id="next")[0] is True
    scheduler_authority.reconcile_pending()
    sched.run_job(jobs_mod.get_job(job_id), execution_id="after")
    assert gateway.admitted == [[True, "item-42"]]
