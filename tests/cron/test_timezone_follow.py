"""A running scheduler follows an edited ``timezone``, and pending cron slots keep their local time.

The gateway's import-time bridge used to copy config.yaml's ``timezone`` into ``HERMES_TIMEZONE``,
which outranks the file, so any process that had imported ``gateway.run`` kept the startup zone. The
standalone cron daemon imports it lazily, on its first delivery without a live adapter.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Runs the real daemon entry point in a clean process; the scheduler seam edits config.yaml between
# reads, as an operator would while the daemon runs.
_DAEMON = """
import json, os, sys, threading
from pathlib import Path
import hermes_time
from cron.daemon import run_cron_daemon
from cron.scheduler_provider import _profile_cron_scope

hermes_time._CONFIG_RECHECK_SECONDS = 0.0
home = Path(os.environ["HERMES_HOME"])
seen = {}

def read(label):
    with _profile_cron_scope(home):
        from tools.code_execution_env import _build_child_env
        child = _build_child_env(rpc_endpoint="x", rpc_token="x", tmpdir=str(home), child_python=sys.executable)
        seen[label] = [hermes_time.get_timezone_name(), child.get("TZ")]

class Scheduler:
    def start(self, stop, **kw):
        from cron.scheduler_delivery import _deliver_result
        before = "gateway.run" in sys.modules
        with _profile_cron_scope(home):
            _deliver_result({"id": "j", "name": "j", "deliver": "ntfy:topic"}, "hi")  # refused port
        seen["bridged_by_delivery"] = [before, "gateway.run" in sys.modules]
        read("start")
        for label, text in json.loads(os.environ["EDITS"]):
            config = home / "config.yaml"
            mtime = config.stat().st_mtime_ns + 1_000_000_000
            config.write_text(text, encoding="utf-8")
            os.utime(config, ns=(mtime, mtime))
            read(label)
        seen["inherited"] = os.environ.get("HERMES_TIMEZONE")

run_cron_daemon(install_signals=False, scheduler_factory=Scheduler)
print("SEEN=" + json.dumps(seen))
"""


_NTFY = "platforms: {ntfy: {enabled: true, extra: {topic: topic, server: 'http://127.0.0.1:9'}}}\n"


def _daemon(home: Path, edits, *, config: str, dotenv: str = "", env_tz: str | None = None) -> dict:
    home.mkdir()
    (home / "config.yaml").write_text(config + _NTFY, encoding="utf-8")
    (home / ".env").write_text(dotenv, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("HERMES_TIMEZONE", "TZ")}
    env.update(HERMES_HOME=str(home), EDITS=json.dumps(edits), PYTHONPATH=str(ROOT))
    if env_tz:
        env["HERMES_TIMEZONE"] = env_tz
    done = subprocess.run([sys.executable, "-c", _DAEMON], cwd=ROOT, env=env, capture_output=True,
                          text=True, encoding="utf-8", timeout=120, check=False)
    lines = [line for line in done.stdout.splitlines() if line.startswith("SEEN=")]
    assert lines, done.stderr[-2000:]
    seen = json.loads(lines[-1][len("SEEN="):])
    assert seen["bridged_by_delivery"] == [False, True]  # the lazy import this test is about
    return seen


@pytest.mark.platforms("posix")  # Windows children never get TZ
def test_daemon_follows_config_edit_after_delivery_loaded_the_gateway(tmp_path):
    seen = _daemon(tmp_path / "home", [["edited", "timezone: America/New_York\n"]],
                   config="timezone: America/Denver\n", dotenv="HERMES_TIMEZONE=Asia/Tokyo\n")

    assert seen["start"] == ["America/Denver"] * 2  # config.yaml beats a stale .env value
    assert seen["edited"] == ["America/New_York"] * 2
    assert seen["inherited"] is None  # children resolve the zone themselves


@pytest.mark.platforms("posix")
def test_operator_environment_zone_serves_until_config_names_one(tmp_path):
    seen = _daemon(tmp_path / "home", [["named", "timezone: America/New_York\n"], ["removed", "{}\n"]],
                   config="", env_tz="Asia/Kolkata")

    assert seen["start"] == ["Asia/Kolkata"] * 2
    assert seen["named"] == ["America/New_York"] * 2
    assert seen["removed"] == ["Asia/Kolkata"] * 2


# --- pending slots across a zone change ---

WEST, EAST = "America/Denver", "America/New_York"  # -07:00 / -05:00 in January


def _job(expr: str, **kwargs) -> str:
    from cron.jobs import create_job

    return create_job(prompt="x", schedule=expr, name="t", **kwargs)["id"]


def _next(jid: str) -> str:
    from cron.jobs import get_job

    return get_job(jid)["next_run_at"]


def _fires(fake_clock, jid: str, times) -> list[str]:
    """Scan at each instant, completing every fire the way the scheduler does."""
    from cron.jobs import advance_next_run, claim_job_for_fire, get_due_jobs, mark_job_run

    fired = []
    for at in times:
        fake_clock.freeze(datetime.fromisoformat(at))
        if jid in [job["id"] for job in get_due_jobs()]:
            fired.append(at)
            advance_next_run(jid)
            assert claim_job_for_fire(jid)
            mark_job_run(jid, True)
    return fired


def test_move_east_keeps_todays_local_time(hermes_home, fake_clock):
    hermes_home.set_timezone(WEST)
    fake_clock.freeze(datetime.fromisoformat("2026-01-10T12:00:00-07:00"))
    jid = _job("0 22 * * *")
    hermes_home.set_timezone(EAST)

    assert _fires(fake_clock, jid, [
        "2026-01-10T14:01:00-05:00", "2026-01-10T21:59:00-05:00", "2026-01-10T22:00:05-05:00",
        "2026-01-11T00:00:05-05:00", "2026-01-11T22:00:05-05:00",
    ]) == ["2026-01-10T22:00:05-05:00", "2026-01-11T22:00:05-05:00"]


def test_move_east_past_the_local_time_still_fires_once(hermes_home, fake_clock):
    """At 21:30 in the west it is already 23:30 in the east: the slot is late, not lost."""
    hermes_home.set_timezone(WEST)
    fake_clock.freeze(datetime.fromisoformat("2026-01-10T21:30:00-07:00"))
    jid = _job("0 22 * * *")
    hermes_home.set_timezone(EAST)

    assert _fires(fake_clock, jid, [
        "2026-01-10T23:31:00-05:00", "2026-01-11T00:00:05-05:00", "2026-01-11T00:01:05-05:00",
        "2026-01-11T22:00:05-05:00",
    ]) == ["2026-01-11T00:00:05-05:00", "2026-01-11T22:00:05-05:00"]


def test_move_west_does_not_repeat_or_skip_the_day(hermes_home, fake_clock):
    hermes_home.set_timezone(EAST)
    fake_clock.freeze(datetime.fromisoformat("2026-01-10T12:00:00-05:00"))
    jid = _job("0 22 * * *")
    assert _fires(fake_clock, jid, ["2026-01-10T22:00:05-05:00"]) == ["2026-01-10T22:00:05-05:00"]
    hermes_home.set_timezone(WEST)

    assert _fires(fake_clock, jid, [
        "2026-01-10T20:30:00-07:00", "2026-01-10T22:00:05-07:00", "2026-01-11T20:00:05-07:00",
        "2026-01-11T22:00:05-07:00",
    ]) == ["2026-01-11T22:00:05-07:00"]


def test_move_west_during_a_run_does_not_repeat_the_slot(hermes_home, fake_clock):
    from cron.jobs import advance_next_run, claim_job_for_fire, get_due_jobs, mark_job_run

    hermes_home.set_timezone(EAST)
    fake_clock.freeze(datetime.fromisoformat("2026-01-10T12:00:00-05:00"))
    jid = _job("0 22 * * *")
    fake_clock.freeze(datetime.fromisoformat("2026-01-10T22:00:05-05:00"))
    assert [job["id"] for job in get_due_jobs()] == [jid]
    advance_next_run(jid)
    assert claim_job_for_fire(jid)
    hermes_home.set_timezone(WEST)
    fake_clock.freeze(datetime.fromisoformat("2026-01-10T20:05:00-07:00"))
    mark_job_run(jid, True)

    assert _fires(fake_clock, jid, ["2026-01-10T22:00:05-07:00", "2026-01-11T20:00:05-07:00",
                                    "2026-01-11T22:00:05-07:00"]) == ["2026-01-11T22:00:05-07:00"]


@pytest.mark.parametrize(("expr", "pin"), [
    ("0 22 * * *", WEST),           # pinned
    ("2026-01-10T22:00:00", None),  # one-shot: an instant once stored
    ("every 600m", None),
])
def test_zone_change_leaves_other_schedules_alone(hermes_home, fake_clock, expr, pin):
    from cron.jobs import get_due_jobs

    hermes_home.set_timezone(WEST)
    fake_clock.freeze(datetime.fromisoformat("2026-01-10T12:00:00-07:00"))
    jid = _job(expr, timezone=pin)
    stored = _next(jid)
    hermes_home.set_timezone(EAST)
    fake_clock.freeze(datetime.fromisoformat("2026-01-10T14:01:00-05:00"))

    assert get_due_jobs() == []
    assert _next(jid) == stored


def test_slot_beyond_a_dst_change_is_not_a_zone_change(hermes_home, fake_clock):
    from cron.jobs import get_due_jobs

    hermes_home.set_timezone(EAST)
    fake_clock.freeze(datetime.fromisoformat("2026-03-07T23:00:00-05:00"))
    jid = _job("0 22 8 3 *")
    stored = _next(jid)
    assert stored == "2026-03-08T22:00:00-04:00"

    assert get_due_jobs() == []
    assert _next(jid) == stored
