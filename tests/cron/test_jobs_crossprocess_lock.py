"""Regression test for the jobs.json cross-process lock.

Background: ``hermes cron pause`` runs in its own process (CLI → cronjob tool →
``pause_job`` → ``update_job`` → ``save_jobs``), entirely separate from the
gateway process that also writes ``jobs.json`` (``mark_job_run`` /
``advance_next_run`` / due-fast-forward). The module's ``threading.Lock`` only
serializes writers *inside one process*, so a CLI pause issued while the gateway
was live could be silently lost to a concurrent gateway write — the job kept
firing even though the CLI reported "Paused".

``_jobs_lock()`` closes that gap with a short-held cross-process advisory file
lock. This test proves the lock actually excludes a *separate process*, which an
in-process ``threading.Lock`` cannot do.
"""

import errno
import logging
import os
import subprocess
import sys
import textwrap
import time

import pytest

from cron import jobs


# Repo root (parent of the ``cron`` package) so the child process can import it.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(jobs.__file__)))


@pytest.mark.skipif(jobs.fcntl is None, reason="POSIX fcntl/flock required")
def test_jobs_lock_excludes_another_process(tmp_path, monkeypatch):
    cron_dir = tmp_path / "cron"
    output_dir = cron_dir / "output"
    monkeypatch.setattr(jobs, "CRON_DIR", cron_dir)
    monkeypatch.setattr(jobs, "JOBS_FILE", cron_dir / "jobs.json")
    monkeypatch.setattr(jobs, "OUTPUT_DIR", output_dir)

    ready = tmp_path / "child_holds_lock"
    release = tmp_path / "child_may_release"
    blocker_started = tmp_path / "blocker_started"
    blocker_acquired = tmp_path / "blocker_acquired"
    holder = tmp_path / "holder.py"
    holder.write_text(
        textwrap.dedent(
            f"""
            import sys, time, pathlib
            sys.path.insert(0, {_REPO_ROOT!r})
            from cron import jobs

            jobs.CRON_DIR = pathlib.Path({str(cron_dir)!r})
            jobs.JOBS_FILE = jobs.CRON_DIR / "jobs.json"
            jobs.OUTPUT_DIR = jobs.CRON_DIR / "output"

            with jobs._jobs_lock():
                pathlib.Path({str(ready)!r}).write_text("1")
                # Hold the lock until the parent signals (bounded so a wedged
                # test can never hang CI).
                for _ in range(1000):
                    if pathlib.Path({str(release)!r}).exists():
                        break
                    time.sleep(0.01)
            """
        )
    )

    blocker = tmp_path / "blocker.py"
    blocker.write_text(
        textwrap.dedent(
            f"""
            import sys, pathlib
            sys.path.insert(0, {_REPO_ROOT!r})
            from cron import jobs

            jobs.CRON_DIR = pathlib.Path({str(cron_dir)!r})
            jobs.JOBS_FILE = jobs.CRON_DIR / "jobs.json"
            jobs.OUTPUT_DIR = jobs.CRON_DIR / "output"

            pathlib.Path({str(blocker_started)!r}).write_text("1")
            with jobs._jobs_lock():
                pathlib.Path({str(blocker_acquired)!r}).write_text("1")
            """
        )
    )

    child = subprocess.Popen([sys.executable, str(holder)])
    blocker_child = None
    try:
        # Wait until the child is inside the critical section.
        for _ in range(1000):
            if ready.exists():
                break
            time.sleep(0.01)
        assert ready.exists(), "child never acquired _jobs_lock()"

        # While the child holds it, a non-blocking acquire of the SAME lock file
        # from this process must fail. A threading.Lock could never block here.
        lock_file = jobs._jobs_lock_file()
        fd = os.open(str(lock_file), os.O_RDWR | os.O_CREAT)
        try:
            with pytest.raises(OSError):
                jobs.fcntl.flock(fd, jobs.fcntl.LOCK_EX | jobs.fcntl.LOCK_NB)
        finally:
            os.close(fd)

        # A second _jobs_lock() caller in another process should block until the
        # holder releases, rather than falling through with only a process-local
        # threading lock.
        blocker_child = subprocess.Popen([sys.executable, str(blocker)])
        for _ in range(1000):
            if blocker_started.exists():
                break
            time.sleep(0.01)
        assert blocker_started.exists(), "blocker process never started"
        time.sleep(0.05)
        assert not blocker_acquired.exists(), "second process entered _jobs_lock() while held"
    finally:
        release.write_text("1")
        child.wait(timeout=15)
        if blocker_child is not None:
            blocker_child.wait(timeout=15)

    assert blocker_acquired.exists(), "second process did not acquire _jobs_lock() after release"

    # Once the child has released, the lock is freely acquirable again.
    with jobs._jobs_lock():
        pass


@pytest.mark.skipif(jobs.fcntl is None, reason="POSIX fcntl/flock required")
def test_jobs_lock_reports_backend_error_instead_of_contention(monkeypatch, caplog):
    attempts = []

    def fail_flock(fd, operation):
        attempts.append(operation)
        raise OSError(errno.EIO, "synthetic lock I/O failure")

    monkeypatch.setattr(jobs.fcntl, "flock", fail_flock)
    monkeypatch.setattr(jobs, "_JOBS_LOCK_TIMEOUT_SECONDS", 2)

    with caplog.at_level(logging.WARNING, logger="cron.jobs"):
        with jobs._jobs_lock():
            pass  # This store intentionally falls back to process-local locking.

    assert "jobs.json cross-process lock unavailable" in caplog.text
    assert "synthetic lock I/O failure" in caplog.text
    assert "another process is holding" not in caplog.text
    assert attempts == [jobs.fcntl.LOCK_EX | jobs.fcntl.LOCK_NB]


@pytest.mark.skipif(jobs.fcntl is None, reason="POSIX fcntl/flock required")
def test_jobs_lock_retries_eacces_contention(monkeypatch):
    real_flock = jobs.fcntl.flock
    attempts = 0

    def contend_once(fd, operation):
        nonlocal attempts
        if operation == jobs.fcntl.LOCK_EX | jobs.fcntl.LOCK_NB:
            attempts += 1
            if attempts == 1:
                raise OSError(errno.EACCES, "synthetic filesystem lock contention")
        return real_flock(fd, operation)

    monkeypatch.setattr(jobs.fcntl, "flock", contend_once)
    with jobs._jobs_lock():
        assert attempts == 2  # Retry the lock, rather than entering without it.


@pytest.mark.skipif(jobs.fcntl is None, reason="POSIX fcntl/flock required")
def test_fire_claim_fence_refuses_when_backend_fails(monkeypatch, caplog):
    job_id = jobs.create_job(prompt="x", schedule="every 5m")["id"]
    claim = jobs.claim_job_for_fire(job_id, return_job=True)
    assert isinstance(claim, dict)
    owner = claim["fire_claim"]["by"]
    attempts = []

    def fail_flock(fd, operation):
        attempts.append(operation)
        raise OSError(errno.EIO, "synthetic lock I/O failure")

    with monkeypatch.context() as patch:
        patch.setattr(jobs.fcntl, "flock", fail_flock)
        patch.setattr(jobs, "_JOBS_LOCK_TIMEOUT_SECONDS", 2)
        with jobs.fire_claim_fence(job_id, expected_owner=owner) as owns_claim:
            assert owns_claim is False

    assert attempts == [jobs.fcntl.LOCK_EX | jobs.fcntl.LOCK_NB]
    assert "Cron fire fence unavailable" in caplog.text
    with jobs.fire_claim_fence(job_id, expected_owner=owner) as owns_claim:
        assert owns_claim is True
