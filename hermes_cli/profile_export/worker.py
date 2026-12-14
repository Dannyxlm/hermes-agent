"""Private, single-use web export worker. One request on stdin and a one-byte result on stdout."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

from agent.memory_provider import spawn_context_thread
from hermes_cli import profiles
from hermes_cli.profile_export.policy import MaskPolicy
from hermes_cli.profiles_export_scrub import ExportTooLarge, WebExport


def _build(job: dict, root: Path, released: threading.Event) -> bytes:
    name = job["name"]
    profile = profiles.get_profile_dir(name)
    stat = profile.stat()
    if (not profiles.profile_exists(name)
            or [stat.st_dev, stat.st_ino] != job["identity"]
            or root.is_relative_to(profile.resolve(strict=True))):
        return b"X"
    policy = MaskPolicy(**job["policy"])
    policy.install()
    export = WebExport(policy.scrub, job["bytes"], released.is_set)
    try:
        profiles.export_profile(name, str(root / "profile.tar.gz"), job["extra"], web=export)
    except ExportTooLarge:
        return b"L"
    except UnicodeError:
        return b"X"
    except ValueError:
        return b"V"
    return b"K"


def main() -> None:
    # The supervisor owns this private directory. Both the raw copy and the sibling tar temp
    # must be under it even if the platform would normally choose a different temp directory.
    root = Path.cwd()
    identity = root.lstat()
    if (not root.name.startswith("hermes-profile-export-")
            or os.environ.pop("HERMES_EXPORT_SCRATCH_ID", "") != f"{identity.st_dev}:{identity.st_ino}"):
        raise RuntimeError("Missing job directory")
    tempfile.tempdir = str(root)
    released = threading.Event()

    def watch_parent() -> None:
        # EOF on supervisor death. Check between files instead of injecting an exception that
        # can itself interrupt TemporaryDirectory cleanup. Normal cancellation kills immediately.
        os.read(0, 1)
        released.set()

    try:
        job = json.loads(sys.stdin.buffer.readline())
        spawn_context_thread(watch_parent, name="export-owner-watch").start()
        result = _build(job, root, released)
        os.write(1, result)
        if result == b"K":
            released.wait()
    finally:
        # Retain custody through handoff. A parent can die immediately after writing the release
        # byte. The parent in turn waits for process exit before its crash-fallback cleanup.
        os.chdir(root.parent)
        if os.path.samestat(identity, root.lstat()):
            shutil.rmtree(root)
