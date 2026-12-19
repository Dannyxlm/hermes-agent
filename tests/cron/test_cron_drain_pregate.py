"""Pre-script gateway drain gate and owner_restarting retry tests.

Covers all five cron job shapes across simulated gateway ``draining -> ready``
transitions (``pure-agent``, ``script+agent``, ``monitor+agent``, ``one-shot``,
and manual ``hermes cron run``), plus TOCTOU ``owner_restarting`` retries and
standalone ``cron/daemon.py`` drain detection — proving zero double-fires, zero
consumed triggers, and zero false cron incidents.
"""

from __future__ import annotations

import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import cron.daemon as daemon_mod
import cron.jobs as jobs_mod
import cron.scheduler as sched
import cron.unreachable_retry as ur
from cron import dispatch_hold, executions, incidents, scheduler_authority
from gateway import drain_control, session_cron
from hermes_cli import cron as cron_cli
from hermes_cli import gateway_client, gateway_runtime
from hermes_cli.gateway_client import GatewayRPCError, GatewayUnavailableError
from hermes_cli.gateway_runtime import GatewayDiscovery
from persistence.core.errors import AuthorityRefusal


@pytest.fixture()
def cron_env(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with controllable clock and gateway discovery state."""
    home = tmp_path / "hermes"
    (home / "cron").mkdir(parents=True)
    (home / "scripts").mkdir(parents=True)
    (home / "config.yaml").write_text("{}\n", encoding="utf-8")

    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    monkeypatch.setattr(jobs_mod, "HERMES_DIR", home)
    monkeypatch.setattr(jobs_mod, "CRON_DIR", home / "cron")
    monkeypatch.setattr(jobs_mod, "JOBS_FILE", home / "cron" / "jobs.json")
    monkeypatch.setattr(jobs_mod, "OUTPUT_DIR", home / "cron" / "output")
    monkeypatch.setattr(executions, "EXECUTIONS_FILE", home / "cron" / "executions.db")
    monkeypatch.setattr(incidents, "EXECUTIONS_FILE", home / "cron" / "executions.db")
    monkeypatch.setattr(sched, "_hermes_home", home)
    monkeypatch.setattr(sched, "_sweep_mcp_orphans", lambda: None)
    monkeypatch.setattr(sched, "_maybe_run_worktree_maintenance", lambda: None)
    monkeypatch.setattr(scheduler_authority, "reconcile_pending", lambda **_kw: None)
    monkeypatch.setattr(drain_control, "drain_requested", lambda home=None: False)
    monkeypatch.setattr(session_cron, "owner_for_home", lambda _home: None)
    sched._running_job_ids.clear()
    dispatch_hold._hold_since.clear()

    clock = {"now": datetime(2026, 12, 19, 10, 0, 0, tzinfo=UTC)}
    monkeypatch.setattr(jobs_mod, "_hermes_now", lambda: clock["now"])
    monkeypatch.setattr(ur, "_hermes_now", lambda: clock["now"])
    monkeypatch.setattr(sched, "_hermes_now", lambda: clock["now"])
    monkeypatch.setattr(incidents, "_hermes_now", lambda: clock["now"])

    gw = {"discovery": GatewayDiscovery("draining", reason_code=None)}
    monkeypatch.setattr(
        gateway_runtime,
        "discover_gateway_endpoint",
        lambda _home, **_kw: gw["discovery"],
    )

    return {"home": home, "clock": clock, "gw": gw}


def _make_due(job_id: str, when: datetime) -> str:
    slot = when.replace(microsecond=0).isoformat()
    stored = jobs_mod.load_jobs()
    next(j for j in stored if j["id"] == job_id)["next_run_at"] = slot
    jobs_mod.save_jobs(stored)
    return slot


def _install_local_agent_bridge(monkeypatch, home: Path):
    """Run ``run_canonical_job`` locally through real ``_prepare_job_prompt`` (real scripts &
    monitors) while stubbing only ``AIAgent`` so zero external LLM calls occur."""
    agent_calls: list[dict] = []

    fake_db = MagicMock()
    fake_db.get_compression_tip.side_effect = lambda sid: sid
    fake_db.sessions = MagicMock()
    fake_db.sessions.get.return_value = None
    fake_authority = SimpleNamespace(persistence=fake_db)

    def fake_canonical(job, *, extra_prompt=None, cancel_event=None, execution_id=None):
        eid = execution_id or job.get("execution_id") or "exec-local"
        token = session_cron.bind_execution(fake_authority, f"sess-{eid}", job["id"], eid)
        try:
            return sched.run_job(
                job, extra_prompt=extra_prompt, cancel_event=cancel_event, execution_id=eid
            )
        finally:
            session_cron._execution.reset(token)

    class _FakeAgent:
        def __init__(self, **_kw):
            self.session_api_calls = 1
            self._incremental_persistence_failed = False

        def run_conversation(self, prompt, **_kw):
            agent_calls.append({"prompt": prompt})
            return {"final_response": "ok: completed", "total_tokens": 10}

        def close(self):
            return None

    monkeypatch.setattr(scheduler_authority, "run_canonical_job", fake_canonical)
    monkeypatch.setattr("cron.scheduler_delivery._resolve_origin", lambda *_a, **_kw: None)
    monkeypatch.setattr("hermes_cli.env_loader.load_hermes_dotenv", lambda *_a, **_kw: ())
    monkeypatch.setattr("hermes_cli.env_loader.reset_secret_source_cache", lambda *_a, **_kw: None)
    monkeypatch.setattr(sched, "_open_cron_session_db", lambda *_a, **_kw: fake_db)
    monkeypatch.setattr(
        "hermes_cli.runtime_provider.resolve_runtime_provider",
        lambda *_a, **_kw: {
            "api_key": "test-key",
            "base_url": "https://example.invalid/v1",
            "provider": "openrouter",
            "api_mode": "chat_completions",
        },
    )
    monkeypatch.setattr("run_agent.AIAgent", _FakeAgent)
    return agent_calls


def test_pure_agent_defers_during_drain_then_fires_once_ready(cron_env, monkeypatch):
    """Shape 1 (pure-agent): deferred untouched during drain, runs once on ready, zero double-fires."""
    agent_calls = _install_local_agent_bridge(monkeypatch, cron_env["home"])
    job = jobs_mod.create_job(prompt="check inbox", schedule="every 1h", name="pure-agent", deliver="local")
    due_slot = _make_due(job["id"], cron_env["clock"]["now"] - timedelta(seconds=30))

    # Draining tick: held before advance/claim/execution, zero errors or incidents.
    assert sched.tick(verbose=False, sync=True) == 0
    stored = jobs_mod.get_job(job["id"])
    assert stored["next_run_at"] == due_slot
    assert stored["last_run_at"] is None
    assert stored["last_status"] is None
    assert "last_fire_error" not in stored
    assert "pending_slot" not in stored
    assert agent_calls == []
    assert incidents.list_incidents() == []
    assert executions.list_executions(job_id=job["id"]) == []

    # Gateway becomes ready: fires once and advances cleanly.
    cron_env["gw"]["discovery"] = GatewayDiscovery("ready")
    cron_env["clock"]["now"] += timedelta(seconds=60)
    assert sched.tick(verbose=False, sync=True) == 1
    assert len(agent_calls) == 1
    after = jobs_mod.get_job(job["id"])
    assert after["last_status"] == "ok"
    assert after["next_run_at"] != due_slot
    assert incidents.list_incidents() == []

    # Follow-up tick: zero double-fire.
    cron_env["clock"]["now"] += timedelta(seconds=60)
    assert sched.tick(verbose=False, sync=True) == 0
    assert len(agent_calls) == 1
    assert incidents.list_incidents() == []


def test_script_plus_agent_does_not_consume_trigger_during_drain(cron_env, monkeypatch):
    """Shape 2 (script+agent): pre-run script never executes during drain, so its one-shot
    trigger file is preserved until gateway readiness and consumed exactly once."""
    home = cron_env["home"]
    agent_calls = _install_local_agent_bridge(monkeypatch, home)

    trigger = home / "ready.trigger"
    trigger.write_text("invoice-42\n", encoding="utf-8")
    runs_log = home / "script_runs.log"
    script = home / "scripts" / "consume_trigger.sh"
    script.write_text(
        "#!/bin/sh\n"
        f"echo run >> {runs_log}\n"
        f"if [ -f {trigger} ]; then\n"
        f"  payload=$(cat {trigger})\n"
        f"  rm -f {trigger}\n"
        "  echo \"{\\\"wakeAgent\\\": true, \\\"item\\\": \\\"$payload\\\"}\"\n"
        "else\n"
        "  echo '{\"wakeAgent\": false}'\n"
        "fi\n",
        encoding="utf-8",
    )
    script.chmod(0o755)

    job = jobs_mod.create_job(
        prompt="process trigger payload",
        schedule="every 1h",
        name="script-agent",
        script="consume_trigger.sh",
        deliver="local",
    )
    due_slot = _make_due(job["id"], cron_env["clock"]["now"] - timedelta(seconds=20))

    # Draining tick (also test restart_wait sub-state): script MUST NOT run, trigger stays intact.
    cron_env["gw"]["discovery"] = GatewayDiscovery("draining", reason_code="restart_wait")
    assert sched.tick(verbose=False, sync=True) == 0
    assert not runs_log.exists(), "pre-run script must not execute while gateway is draining"
    assert trigger.exists(), "trigger file must not be consumed while gateway is draining"
    assert jobs_mod.get_job(job["id"])["next_run_at"] == due_slot
    assert agent_calls == []
    assert incidents.list_incidents() == []

    # Gateway becomes ready: script runs once, consumes trigger, wakes agent once.
    cron_env["gw"]["discovery"] = GatewayDiscovery("ready")
    cron_env["clock"]["now"] += timedelta(seconds=60)
    assert sched.tick(verbose=False, sync=True) == 1
    assert runs_log.read_text(encoding="utf-8").splitlines() == ["run"]
    assert not trigger.exists()
    assert len(agent_calls) == 1
    assert "invoice-42" in agent_calls[0]["prompt"]
    assert jobs_mod.get_job(job["id"])["last_status"] == "ok"
    assert incidents.list_incidents() == []

    # Next tick: zero double-fire.
    cron_env["clock"]["now"] += timedelta(seconds=60)
    assert sched.tick(verbose=False, sync=True) == 0
    assert runs_log.read_text(encoding="utf-8").splitlines() == ["run"]
    assert len(agent_calls) == 1


def test_monitor_plus_agent_does_not_burn_hash_during_drain(cron_env, monkeypatch):
    """Shape 3 (monitor+agent): monitor_script never executes during drain, so its change
    event is not swallowed before the gateway can run the agent."""
    home = cron_env["home"]
    agent_calls = _install_local_agent_bridge(monkeypatch, home)

    runs_log = home / "monitor_runs.log"
    mon = home / "scripts" / "watch_alerts.sh"
    mon.write_text(
        "#!/bin/sh\n"
        f"echo poll >> {runs_log}\n"
        "echo 'ALERT: disk 86%'\n",
        encoding="utf-8",
    )
    mon.chmod(0o755)

    job = jobs_mod.create_job(
        prompt="triage alert",
        schedule="every 1h",
        name="monitor-agent",
        monitor_script="watch_alerts.sh",
        deliver="local",
    )
    due_slot = _make_due(job["id"], cron_env["clock"]["now"] - timedelta(seconds=20))

    # Gateway mid-restart (starting): monitor script must not execute or store a hash.
    cron_env["gw"]["discovery"] = GatewayDiscovery("starting")
    assert sched.tick(verbose=False, sync=True) == 0
    assert not runs_log.exists(), "monitor_script must not run while gateway is restarting"
    assert jobs_mod.get_job(job["id"])["next_run_at"] == due_slot
    assert agent_calls == []
    assert incidents.list_incidents() == []

    # Gateway ready: monitor runs once, observes change, wakes agent once.
    cron_env["gw"]["discovery"] = GatewayDiscovery("ready")
    cron_env["clock"]["now"] += timedelta(seconds=60)
    assert sched.tick(verbose=False, sync=True) == 1
    assert runs_log.read_text(encoding="utf-8").splitlines() == ["poll"]
    assert len(agent_calls) == 1
    assert "ALERT: disk 86%" in agent_calls[0]["prompt"]
    assert jobs_mod.get_job(job["id"])["last_status"] == "ok"
    assert incidents.list_incidents() == []

    # Next tick: zero double-fire.
    cron_env["clock"]["now"] += timedelta(seconds=60)
    assert sched.tick(verbose=False, sync=True) == 0
    assert runs_log.read_text(encoding="utf-8").splitlines() == ["poll"]
    assert len(agent_calls) == 1


def test_oneshot_survives_drain_longer_than_grace_and_fires_once(cron_env, monkeypatch):
    """Shape 4 (one-shot): survives a >120s drain without losing its grace window or repeat
    budget, fires exactly once when ready, then completes cleanly."""
    agent_calls = _install_local_agent_bridge(monkeypatch, cron_env["home"])
    t0 = cron_env["clock"]["now"]
    run_at = t0 + timedelta(seconds=30)
    job = jobs_mod.create_job(
        prompt="send one-shot reminder",
        schedule=run_at.isoformat(),
        name="oneshot-agent",
        deliver="local",
    )

    # Tick 1 & 2 while draining (spanning past the 120s one-shot grace window).
    cron_env["clock"]["now"] = run_at + timedelta(seconds=30)
    assert sched.tick(verbose=False, sync=True) == 0
    mid1 = jobs_mod.get_job(job["id"])
    assert mid1 is not None and mid1["state"] == "scheduled"
    assert mid1["repeat"] == {"times": 1, "completed": 0}
    assert mid1.get("run_claim") is None
    assert incidents.list_incidents() == []

    cron_env["clock"]["now"] = run_at + timedelta(seconds=100)
    assert sched.tick(verbose=False, sync=True) == 0
    mid2 = jobs_mod.get_job(job["id"])
    assert mid2 is not None and mid2["state"] == "scheduled"
    assert mid2["repeat"] == {"times": 1, "completed": 0}
    assert agent_calls == []

    # Gateway becomes ready at +190s (> 120s grace): dispatch_hold preserves grace -> fires once!
    cron_env["gw"]["discovery"] = GatewayDiscovery("ready")
    cron_env["clock"]["now"] = run_at + timedelta(seconds=190)
    assert sched.tick(verbose=False, sync=True) == 1
    assert len(agent_calls) == 1
    done = jobs_mod.get_job(job["id"])
    assert done is not None
    assert done["state"] == "completed"
    assert done["next_run_at"] is None
    assert done["repeat"] == {"times": 1, "completed": 1}
    assert done["last_status"] == "ok"
    assert incidents.list_incidents() == []

    # Next tick: completed one-shot never double-fires.
    cron_env["clock"]["now"] += timedelta(seconds=60)
    assert sched.tick(verbose=False, sync=True) == 0
    assert len(agent_calls) == 1


def test_manual_hermes_cron_run_defers_cleanly_during_drain_then_runs_once(cron_env, monkeypatch, capsys):
    """Shape 5 (manual ``hermes cron run``): refuses cleanly before claiming or running scripts
    while draining, then executes once when ready without mutating the scheduled slot or filing
    incidents."""
    home = cron_env["home"]
    agent_calls = _install_local_agent_bridge(monkeypatch, home)

    runs_log = home / "manual_script.log"
    script = home / "scripts" / "manual_collect.sh"
    script.write_text(f"#!/bin/sh\necho ran >> {runs_log}\necho payload\n", encoding="utf-8")
    script.chmod(0o755)

    job = jobs_mod.create_job(
        prompt="manual report",
        schedule="every 2h",
        name="manual-script-job",
        script="manual_collect.sh",
        deliver="local",
    )
    scheduled_slot = job["next_run_at"]

    # Manual run while gateway is draining: skipped before claim, zero script runs, zero incidents.
    rc_drain = cron_cli._job_action("run", job["id"], "Triggered")
    out_drain = capsys.readouterr().out
    assert rc_drain == 0
    assert "draining" in out_drain.lower()
    assert not runs_log.exists()
    assert agent_calls == []
    after_drain = jobs_mod.get_job(job["id"])
    assert after_drain["next_run_at"] == scheduled_slot
    assert after_drain["last_run_at"] is None
    assert after_drain["last_status"] is None
    assert incidents.list_incidents() == []
    assert executions.list_executions(job_id=job["id"]) == []

    # Gateway becomes ready: manual run succeeds once, scheduled slot stays untouched.
    cron_env["gw"]["discovery"] = GatewayDiscovery("ready")
    rc_ready = cron_cli._job_action("run", job["id"], "Triggered")
    out_ready = capsys.readouterr().out
    assert rc_ready == 0
    assert "Ran now: succeeded" in out_ready
    assert runs_log.read_text(encoding="utf-8").splitlines() == ["ran"]
    assert len(agent_calls) == 1
    after_ready = jobs_mod.get_job(job["id"])
    assert after_ready["next_run_at"] == scheduled_slot
    assert after_ready["last_status"] == "ok"
    assert incidents.list_incidents() == []


def test_toctou_owner_restarting_retries_script_and_monitor_jobs_without_incidents(cron_env, monkeypatch):
    """TOCTOU fallback: when the gateway enters draining right after tick pre-gate (inside
    ``run_canonical_job`` before admission), ``owner_restarting`` flags even script/monitor jobs
    for bounded retry, files zero cron incidents while retries remain, and alerts on exhaustion."""
    home = cron_env["home"]
    cron_env["gw"]["discovery"] = GatewayDiscovery("ready")

    # Gateway rejects connect_gateway with the exact production error before observe/scripts run.
    @asynccontextmanager
    async def draining_connect(*_a, **_kw):
        raise GatewayUnavailableError("Gateway draining: not_ready", "draining", None)
        yield  # pragma: no cover

    monkeypatch.setattr(gateway_client, "connect_gateway", draining_connect)

    script = home / "scripts" / "toctou.sh"
    script.write_text("#!/bin/sh\necho never\n", encoding="utf-8")
    script.chmod(0o755)

    job = jobs_mod.create_job(
        prompt="hourly health",
        schedule="every 2h",
        name="toctou-script-agent",
        script="toctou.sh",
        deliver="local",
    )
    _make_due(job["id"], cron_env["clock"]["now"] - timedelta(seconds=10))

    # Rungs 1..3: each TOCTOU drain schedules a bounded retry with zero incidents filed.
    for attempt, expected_delay in enumerate(ur.OWNER_RESTARTING_RETRY_DELAYS_SECONDS, start=1):
        assert sched.tick(verbose=False, sync=True) == 1
        stored = jobs_mod.get_job(job["id"])
        assert stored[ur.STATE_KEY]["cause"] == ur.OWNER_RESTARTING_CAUSE
        assert stored[ur.STATE_KEY]["attempt"] == attempt
        assert incidents.list_incidents() == [], f"no false incident on retry rung {attempt}"
        retry_dt = datetime.fromisoformat(stored["next_run_at"])
        assert retry_dt == cron_env["clock"]["now"] + timedelta(seconds=expected_delay)
        cron_env["clock"]["now"] = retry_dt + timedelta(seconds=1)

    # 4th consecutive drain exhausts the ladder: now an incident IS filed and schedule resets.
    assert sched.tick(verbose=False, sync=True) == 1
    exhausted = jobs_mod.get_job(job["id"])
    assert exhausted.get(ur.STATE_KEY) is None
    assert len(incidents.list_incidents()) == 1


def test_toctou_manual_run_owner_restarting_files_zero_incidents_and_keeps_slot(cron_env, monkeypatch):
    """If a manual ``hermes cron run`` slips past the pre-gate and hits ``Gateway draining`` in
    ``run_canonical_job``, it never alters the scheduled slot and files zero cron incidents."""
    cron_env["gw"]["discovery"] = GatewayDiscovery("ready")

    @asynccontextmanager
    async def draining_connect(*_a, **_kw):
        raise GatewayUnavailableError("Gateway draining: not_ready", "draining", None)
        yield  # pragma: no cover

    monkeypatch.setattr(gateway_client, "connect_gateway", draining_connect)

    job = jobs_mod.create_job(prompt="manual check", schedule="every 4h", name="manual-toctou", deliver="local")
    slot = job["next_run_at"]

    rc = cron_cli._job_action("run", job["id"], "Triggered")
    assert rc == 1  # honest failure for the interactive caller
    after = jobs_mod.get_job(job["id"])
    assert after["next_run_at"] == slot
    assert after.get(ur.STATE_KEY) is None
    assert incidents.list_incidents() == []


def test_owner_restarting_classification_and_post_script_guard():
    """``owner_restarting`` recognizes draining/retired RPC + AuthorityRefusal errors, and
    respects the post-script guard when ``pre_script=False``."""
    draining_exc = GatewayUnavailableError("Gateway draining: not_ready", "draining", None)
    rpc_draining = GatewayRPCError("runtime_draining", code=4001)
    rpc_retired = GatewayRPCError("runtime_retired", code=4001)
    inproc_draining = AuthorityRefusal("runtime_draining")
    unrelated = GatewayUnavailableError("Gateway inaccessible: auth", "inaccessible", "authorization")

    for exc in (draining_exc, rpc_draining, rpc_retired, inproc_draining):
        assert ur.is_owner_restarting_failure(exc) is True
    assert ur.is_owner_restarting_failure(unrelated) is False

    # Post-script (pre_script=False) must NOT retry a script/monitor job.
    script_job = {"id": "j1", "script": "consume.sh"}
    assert ur.flag_transient_retry_failure(script_job, draining_exc, pre_script=False) is None
    assert "_owner_restarting" not in script_job

    # Pre-script (pre_script=True) safely retries a script/monitor job.
    assert ur.flag_transient_retry_failure(script_job, draining_exc, pre_script=True) == ur.OWNER_RESTARTING_CAUSE
    assert script_job["_owner_restarting"] is True

    # Manual extra-fire never enters the scheduled retry ladder even with pre_script=True.
    extra_job = {
        "id": "j2",
        "fire_claim": {"at": "2026-12-19T10:00:00+00:00", "by": "m:1", "extra_slot": "2026-12-19T12:00:00+00:00"},
    }
    assert ur.flag_transient_retry_failure(extra_job, draining_exc, pre_script=True) is None


def test_cron_daemon_can_dispatch_pauses_on_live_gateway_drain_and_starting(tmp_path, monkeypatch):
    """Standalone ``hermes cron daemon`` pauses dispatch on live gateway ``draining``/``starting``
    states even without ``.drain_request.json``, and resumes on ``ready`` or ``absent``."""
    root = tmp_path / "hermes"
    root.mkdir()
    stop = threading.Event()
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    monkeypatch.setattr(drain_control, "drain_requested", lambda home=None: False)
    monkeypatch.setattr(session_cron, "owner_for_home", lambda _home: None)

    for state, reason, expected in [
        ("draining", None, False),
        ("draining", "restart_wait", False),
        ("starting", None, False),
        ("ready", None, True),
        ("absent", None, True),
    ]:
        monkeypatch.setattr(
            gateway_runtime,
            "discover_gateway_endpoint",
            lambda _home, _s=state, _r=reason, **_kw: GatewayDiscovery(_s, reason_code=_r),
        )
        assert daemon_mod._cron_daemon_can_dispatch(stop, root) is expected, f"state={state} reason={reason}"


def test_no_agent_script_still_runs_when_tick_defers_agent_jobs_on_drain(cron_env, monkeypatch):
    """A ``no_agent=True`` job in the same tick still fires while agent jobs defer on drain."""
    home = cron_env["home"]
    counter = home / "no_agent_runs.txt"
    script = home / "scripts" / "plain.sh"
    script.write_text(f"#!/bin/sh\necho ok >> {counter}\necho ok\n", encoding="utf-8")
    script.chmod(0o755)

    no_agent_job = jobs_mod.create_job(
        prompt=None, schedule="every 1h", name="no-agent", script="plain.sh", no_agent=True, deliver="local"
    )
    agent_job = jobs_mod.create_job(prompt="agent work", schedule="every 1h", name="agent", deliver="local")
    due_at = cron_env["clock"]["now"] - timedelta(seconds=15)
    _make_due(no_agent_job["id"], due_at)
    agent_slot = _make_due(agent_job["id"], due_at)

    assert sched.tick(verbose=False, sync=True) == 1
    assert counter.read_text(encoding="utf-8").splitlines() == ["ok"]
    assert jobs_mod.get_job(agent_job["id"])["next_run_at"] == agent_slot
    assert jobs_mod.get_job(agent_job["id"])["last_run_at"] is None
    assert incidents.list_incidents() == []


def test_toctou_rpc_runtime_draining_retries_monitor_job_without_incident(cron_env, monkeypatch):
    """When ``connect_gateway`` succeeds (e.g. ``restart_wait``) and ``cron.submit`` refuses
    with ``GatewayRPCError("runtime_draining")`` while ``cron.recover`` confirms ``missing``,
    a ``monitor+agent`` job enters the ``owner_restarting`` retry ladder with zero monitor runs
    and zero cron incidents."""
    home = cron_env["home"]
    cron_env["gw"]["discovery"] = GatewayDiscovery("ready")

    runs_log = home / "rpc_monitor.log"
    mon = home / "scripts" / "rpc_mon.sh"
    mon.write_text(f"#!/bin/sh\necho ran >> {runs_log}\necho changed\n", encoding="utf-8")
    mon.chmod(0o755)

    class _FakeClient:
        async def rpc(self, method, **_params):
            if method == "cron.submit":
                raise GatewayRPCError("runtime_draining", code=4001)
            if method == "cron.recover":
                return {"status": "missing", "result": None}
            raise AssertionError(f"unexpected rpc {method}")

    @asynccontextmanager
    async def draining_rpc_connect(*_a, **_kw):
        yield _FakeClient()

    monkeypatch.setattr(gateway_client, "connect_gateway", draining_rpc_connect)

    job = jobs_mod.create_job(
        prompt="check monitor change",
        schedule="every 2h",
        name="rpc-draining-monitor",
        monitor_script="rpc_mon.sh",
        deliver="local",
    )
    _make_due(job["id"], cron_env["clock"]["now"] - timedelta(seconds=10))

    assert sched.tick(verbose=False, sync=True) == 1
    assert not runs_log.exists(), "monitor_script must not run when submit is refused pre-admission"
    stored = jobs_mod.get_job(job["id"])
    assert stored[ur.STATE_KEY]["cause"] == ur.OWNER_RESTARTING_CAUSE
    assert stored[ur.STATE_KEY]["attempt"] == 1
    assert incidents.list_incidents() == []
