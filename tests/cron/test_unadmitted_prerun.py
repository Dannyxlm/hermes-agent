"""Pre-run script output survives a gateway restart that lands between the script and its admission.

The script may consume its trigger, so a re-run finds nothing to do: the output an owner never admitted
reaches the agent once, stamped with its age unless a prompt re-run forwards it, and is never lost
behind a quiet "ok".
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
            self.prepared = json.loads(journal.read_text(encoding="utf-8"))["prepared"]
            self.admitted.append(self.prepared["prerun_script"])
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


def _refused_tick(gateway):
    gateway.refuse = GatewayRPCError("runtime_draining", code=4001)
    _tick()
    gateway.refuse = None


def _state_job(home, clock):
    """A due job whose script prints the current state, or fails while the state file is missing."""
    (home / "scripts" / "state.py").write_text(
        "from pathlib import Path\n"
        "print((Path(__file__).resolve().parent.parent / 'state').read_text())\n", encoding="utf-8")
    job = jobs_mod.create_job(prompt="report", schedule="every 2h", name="s", script="state.py", deliver="local")
    _make_due(job["id"], clock)
    return job["id"]


def test_a_later_fire_reads_the_state_again_and_stamps_the_kept_output(env):
    """Repeated refusals keep every output under its own time; the current state comes last."""
    home, clock, gateway = env
    job_id = _state_job(home, clock)
    for state, minutes in (("status=v1", 5), ("status=v2", 110)):  # soon or late: neither is the re-run
        (home / "state").write_text(state, encoding="utf-8")
        _refused_tick(gateway)
        clock["now"] += timedelta(minutes=minutes)
        _make_due(job_id, clock)
    (home / "state").write_text("status=v3", encoding="utf-8")
    _tick()
    [[ok, text]] = gateway.admitted
    assert ok
    assert text.split("\n\n")[1:] == [
        "[Script output collected at 2026-12-19T10:00:00+00:00]\nstatus=v1",
        "[Script output collected at 2026-12-19T10:05:00+00:00]\nstatus=v2",
        "[Script output collected at 2026-12-19T11:55:00+00:00]\nstatus=v3"]


def test_a_later_fire_with_nothing_new_still_hands_over_the_kept_output(env):
    """Also behind a monitor: its change is committed with the suppression, so the owner must not be
    asked to commit it again (it would take this run for a stale duplicate and skip the agent)."""
    home, clock, gateway = env
    job_id = _trigger_job(home, clock)
    (home / "scripts" / "watch.py").write_text("print('watched')\n", encoding="utf-8")
    jobs_mod.update_job(job_id, {"monitor_script": "watch.py"})
    _make_due(job_id, clock)
    _refused_tick(gateway)
    clock["now"] += timedelta(days=1)
    _make_due(job_id, clock)
    _tick()
    [[ok, text]] = gateway.admitted
    assert ok and "collected at 2026-12-19T10:00:00+00:00]\nitem-42\n" in text
    assert text.endswith("Nothing new to report.") and gateway.prepared["monitor_state"] is None
    assert jobs_mod.get_job(job_id)["last_status"] == "ok"


def test_a_failed_script_is_run_again_and_does_not_drop_kept_output(env):
    home, clock, gateway = env
    job_id = _state_job(home, clock)
    _refused_tick(gateway)  # the script failed: nothing to keep
    clock["now"] += timedelta(seconds=ur.OWNER_RESTARTING_RETRY_DELAYS_SECONDS[0] + 1)
    (home / "state").write_text("status=v1", encoding="utf-8")
    _refused_tick(gateway)  # its re-run succeeds and is kept
    for state in (None, "status=v2"):
        clock["now"] += timedelta(hours=2)
        _make_due(job_id, clock)
        (home / "state").unlink() if state is None else (home / "state").write_text(state, encoding="utf-8")
        _tick()
    failed, recovered = gateway.admitted
    assert failed[0] is False
    assert recovered[0] is True and "status=v1" in recovered[1] and recovered[1].endswith("status=v2")


@pytest.mark.parametrize("edit", [{"script": "other.py"}, {"monitor_script": "watch.py"}])
def test_output_of_edited_settings_is_not_forwarded_and_its_loss_is_visible(env, edit):
    home, clock, gateway = env
    job_id = _trigger_job(home, clock)
    (home / "scripts" / "other.py").write_text("print('{\"wakeAgent\": false}')\n", encoding="utf-8")
    (home / "scripts" / "watch.py").write_text("print('watched')\n", encoding="utf-8")
    _refused_tick(gateway)
    stored = jobs_mod.load_jobs()  # a direct edit keeps the pending re-run
    next(j for j in stored if j["id"] == job_id).update(edit)
    jobs_mod.save_jobs(stored)
    clock["now"] += timedelta(seconds=ur.OWNER_RESTARTING_RETRY_DELAYS_SECONDS[0] + 1)
    _tick()
    assert gateway.admitted == []
    job = jobs_mod.get_job(job_id)
    assert job["last_status"] == "error" and "never reached the agent" in job["last_error"]
    assert len(incidents.list_incidents()) == 1

    clock["now"] += timedelta(hours=4)
    _make_due(job_id, clock)
    _tick()
    assert jobs_mod.get_job(job_id)["last_status"] == "ok", "the loss is reported once"


def test_output_that_cannot_be_kept_is_a_visible_refusal_and_does_not_pause_the_job(env, monkeypatch):
    home, clock, gateway = env
    job_id = _trigger_job(home, clock)

    def disk_full(*_a):
        raise OSError("disk full")
    monkeypatch.setattr(scheduler_pregate, "park_unadmitted", disk_full)
    _refused_tick(gateway)
    job = jobs_mod.get_job(job_id)
    assert job["state"] == "scheduled" and job["last_status"] == "error" and ur.STATE_KEY not in job
    assert len(incidents.list_incidents()) == 1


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
    [[ok, text]] = gateway.admitted
    assert ok and text.count("item-42") == 1
