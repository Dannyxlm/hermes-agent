"""Tests for cron pre-run script failure propagation and cross-platform thread warning hygiene."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from cron import delivery_outcome, delivery_queue, executions, jobs as cron_jobs, prerun_outcome, scheduler, scheduler_authority, scheduler_delivery


def test_prerun_exit_2_propagates_error_streak_typed_cause_and_delivers_report(tmp_path, monkeypatch):
    """A pre-run script exiting 2 + successful reporting turn records last_status='error',
    increments failure_streak, records typed script_failed cause, satisfies stale-error recovery
    predicates, and still delivers the agent's diagnostic report independently."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    script_file = scripts_dir / "check_disk.py"
    script_file.write_text(
        "import sys\nprint('internal secret token=abc123', file=sys.stderr)\nsys.exit(2)\n",
        encoding="utf-8",
    )

    job = cron_jobs.create_job(
        prompt="Summarize the pre-run check status.",
        schedule="every 1h",
        name="Disk watchdog",
        deliver="telegram:12345",
        script="check_disk.py",
    )

    seen_prompts: list[str] = []
    delivered: list[tuple[str, bool]] = []

    class _FakeAgent:
        def __init__(self, *args, **kwargs):
            self.session_id = kwargs.get("session_id", "cron_test")

        def run_conversation(self, prompt, **_kwargs):
            seen_prompts.append(prompt)
            return {"final_response": "Alert: Disk watchdog pre-run script exited with code 2."}

        def close(self):
            pass

    monkeypatch.setattr("run_agent.AIAgent", _FakeAgent)
    monkeypatch.setattr(scheduler, "_load_cron_job_config", lambda j, jid, jn: SimpleNamespace(cfg={}, model="test-model"))
    monkeypatch.setattr(
        scheduler,
        "_resolve_cron_agent_setup",
        lambda j, jid, jn, jc: SimpleNamespace(
            blocked=None, model="test-model", provider="test", base_url=None,
            api_key=None, fallback_notice=None, toolsets=[],
        ),
    )
    monkeypatch.setattr(scheduler, "_open_cron_session_db", lambda j: None)
    monkeypatch.setattr(
        scheduler,
        "_construct_cron_agent",
        lambda cls, j, cfg, setup, **kw: cls(**kw),
    )
    monkeypatch.setattr(
        scheduler,
        "_run_agent_with_watchdog",
        lambda agent, prompt, *a, **kw: agent.run_conversation(prompt),
    )
    monkeypatch.setattr(
        scheduler,
        "_deliver_result",
        lambda j, content, *, for_failure=False, **kw: (delivered.append((content, for_failure)), None)[1],
    )

    monkeypatch.setattr(scheduler_authority, "job_executes_in_gateway", lambda _j: False)

    # First fire: pre-run script exits 2, reporting turn succeeds and queues delivery on reporting lane.
    job_dict = cron_jobs.get_job(job["id"])
    assert job_dict is not None
    fire1 = executions.create_execution(job["id"], source="test")["id"]
    assert scheduler._run_one_job_body(dict(job_dict, execution_id=fire1)) is True

    assert len(seen_prompts) == 1
    assert "## Script Error" in seen_prompts[0]
    assert "Script exited with code 2" in seen_prompts[0]
    assert "abc123" not in seen_prompts[0]

    # Drain the queued reporting turn delivery and settle it: report arrives on reporting lane,
    # while job last_status stays "error" (never masked as "ok").
    delivery_queue.drain(
        lambda j, content, for_failure: (delivered.append((content, for_failure)), None)[1],
        limit=1,
        execution_id=fire1,
    )
    delivery_outcome.settle_queued_delivery(job["id"], fire1)

    assert len(delivered) == 1
    assert "exited with code 2" in delivered[0][0]
    assert delivered[0][1] is False

    stored = cron_jobs.get_job(job["id"])
    assert stored is not None
    assert stored["last_status"] == "error"
    assert stored["failure_streak"] == 1
    assert prerun_outcome.is_prerun_script_error(stored["last_error"])
    assert "2" in (stored["last_error"] or "")
    assert stored["last_delivery_error"] is None
    assert stored["last_failure"]["detail"].startswith("script_failed:")
    exec1 = executions.get_execution(fire1)
    assert exec1 is not None and exec1["status"] == "failed" and exec1["delivery_outcome"] == "delivered"

    # Stale-error recovery predicate recognizes last_status="error" automatically.
    stale_check_time = datetime.now(UTC) + timedelta(hours=3)
    assert cron_jobs._job_is_stale_error_recurring(stored, stored["schedule"], stale_check_time) is True

    # Second fire where delivery refuses independently: failure_streak increments to 2 AND
    # last_delivery_error + ledger delivery_outcome record delivery failure independently.
    fire2 = executions.create_execution(job["id"], source="test")["id"]
    assert scheduler._run_one_job_body(dict(stored, execution_id=fire2)) is True
    delivery_queue.drain(
        lambda j, content, for_failure: "telegram 403 forbidden",
        limit=1,
        execution_id=fire2,
    )
    delivery_outcome.settle_queued_delivery(job["id"], fire2)
    stored2 = cron_jobs.get_job(job["id"])
    assert stored2 is not None
    assert stored2["last_status"] == "error"
    assert stored2["failure_streak"] == 2
    assert stored2["last_delivery_error"] == "telegram 403 forbidden"
    exec2 = executions.get_execution(fire2)
    assert exec2 is not None and exec2["status"] == "failed" and exec2["delivery_outcome"] == "failed"


def test_queued_delivery_settlement_preserves_prerun_error_status(tmp_path, monkeypatch):
    """Settling a queued delivery for a pre-run script failure never flips last_status back to 'ok'."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    job = cron_jobs.create_job(prompt="Check", schedule="every 1h", name="Queued", deliver="telegram:1")
    exec_id = "exec-prerun-1"
    jobs = cron_jobs.load_jobs()
    jobs[0]["canonical_completions"] = [exec_id]
    jobs[0]["last_status"] = "error"
    jobs[0]["last_error"] = "script_failed: Script exited with code 2"
    cron_jobs.save_jobs(jobs)

    monkeypatch.setattr("cron.executions.latest_execution", lambda jid: {"id": exec_id})
    assert delivery_outcome._settle_job_record(job["id"], exec_id, None) is True
    updated = cron_jobs.get_job(job["id"])
    assert updated is not None
    assert updated["last_status"] == "error"
    assert updated["last_delivery_error"] is None

    # Delivery failure updates last_delivery_error independently while preserving last_status="error".
    assert delivery_outcome._settle_job_record(job["id"], exec_id, "photon timeout") is True
    updated2 = cron_jobs.get_job(job["id"])
    assert updated2 is not None
    assert updated2["last_status"] == "error"
    assert updated2["last_delivery_error"] == "photon timeout"


def test_cross_platform_delivery_suppresses_lost_origin_thread_warning_while_same_platform_warns(
    monkeypatch, caplog
):
    """Telegram->Photon cross-platform delivery emits zero lost-thread warnings; same-platform still warns."""
    job = {
        "id": "job-thread-1",
        "deliver": "photon:room-9",
        "origin": {"platform": "telegram", "chat_id": "100", "thread_id": "42"},
    }
    monkeypatch.setattr(scheduler_delivery, "_resolve_target_transport", lambda *a, **kw: (None, "stop"))

    with caplog.at_level(logging.WARNING, logger="cron.scheduler"):
        scheduler_delivery._prepare_target_delivery(
            job,
            {"platform": "photon", "chat_id": "room-9"},
            adapters=None, loop=None, config={}, notify_delivery=False,
            mirror_enabled=False, mirror_text="", delivery_errors=[],
        )
    assert not any("origin has thread_id" in r.getMessage() for r in caplog.records)

    caplog.clear()
    same_platform_job = {
        "id": "job-thread-2",
        "deliver": "telegram:100",
        "origin": {"platform": "telegram", "chat_id": "100", "thread_id": "42"},
    }
    with caplog.at_level(logging.WARNING, logger="cron.scheduler"):
        scheduler_delivery._prepare_target_delivery(
            same_platform_job,
            {"platform": "telegram", "chat_id": "100"},
            adapters=None, loop=None, config={}, notify_delivery=False,
            mirror_enabled=False, mirror_text="", delivery_errors=[],
        )
    assert any("origin has thread_id=42 but delivery target lost it" in r.getMessage() for r in caplog.records)
