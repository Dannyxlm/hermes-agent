"""One supervised web export per gateway. Both HTTP routes share admission and ownership."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

import anyio
from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, Response

from hermes_cli import profiles
from hermes_cli._startup_fast import project_root_str
from hermes_cli.archive_safe import _fsync_parent
from hermes_cli.config_backend import ConfigBackendUnavailable, config_change_version
from hermes_cli.profile_export.policy import MaskPolicy
from hermes_cli.web_deps import late
from hermes_cli.web_server_profiles import _resolve_profile_dir

_require_token = late("_require_token")
_slot = threading.Lock()
_MAX_SECONDS = 3600
_SEND_IDLE_SECONDS = 60
_MAX_BYTES = 8 * 1024**3
_MAX_ENVELOPE = 16 * 1024**2
_FAILED = "Profile export failed. No archive was published."


@dataclass(frozen=True, repr=False)
class _Target:
    name: str
    home: Path
    identity: tuple[int, int]
    config_version: tuple | None
    policy: MaskPolicy

    def payload(self, extra: dict[str, str]) -> bytes:
        message = json.dumps(dict(name=self.name, identity=self.identity, extra=extra,
                                  policy=asdict(self.policy), bytes=_MAX_BYTES)).encode("ascii")
        if len(message) > _MAX_ENVELOPE:
            raise HTTPException(413, "Profile export metadata is too large.")
        return message + b"\n"


def _target(request: Request, name: str) -> _Target:
    _require_token(request)
    session = getattr(request.state, "session", None)
    if session is not None and session.expires_at <= time.time():
        raise HTTPException(401, "Session expired")
    home = _resolve_profile_dir(name)
    grant = getattr(request.state, "native_http_principal", None)
    if grant is not None and Path(grant["profile_id"]) != home.resolve(strict=True):
        raise HTTPException(403, "Profile scope changed")
    stat = home.stat()
    try:
        try:
            version = config_change_version(home / "config.yaml")
        except FileNotFoundError:
            version = None
        policy = MaskPolicy.capture(home)
    except (Exception, ConfigBackendUnavailable):  # health: allow BLE001 -- provider errors can contain unmasked values
        raise HTTPException(503, "Profile masking is unavailable. No archive was published.") from None
    return _Target(name, home, (stat.st_dev, stat.st_ino), version, policy)


def _revalidate(request: Request, target: _Target) -> None:
    if target != _target(request, target.name):
        raise HTTPException(409, "Profile or masking policy changed. Retry the export.")


def _start(target: _Target, root: Path) -> subprocess.Popen:
    # -I excludes the working directory and user site. Pin imports to this release, including
    # when the runtime Python's site-packages also contains an older Hermes distribution.
    command = [sys.executable, "-I", "-B", "-c",
               "import sys;sys.path.insert(0,sys.argv[1]);"
               "from hermes_cli.profile_export.worker import main;main()", project_root_str()]
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}
    scratch = root.stat()
    env.update(HOME=str(root), TMPDIR=str(root), HERMES_HOME=str(target.home.absolute()),
               HERMES_EXPORT_SCRATCH_ID=f"{scratch.st_dev}:{scratch.st_ino}",
               HERMES_RUNTIME_DIR=str(root), HERMES_DISABLE_LAZY_INSTALLS="1")
    # A stopped process can cause asyncio's child watcher to waitpid() on the event loop
    # (observed on Darwin with Python 3.14). Do all pipe I/O and reaping off-loop.
    return subprocess.Popen(command, cwd=root, env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


def _stop(process: subprocess.Popen, ready: bool) -> None:
    # An abort during the initial write can leave buffered stdin. Popen still reaps the child
    # on close, but a final failed flush must not hide the timeout/disconnect that killed it.
    with contextlib.suppress(BrokenPipeError), process:
        if ready and process.stdin is not None:
            try:
                process.stdin.write(b"K")
                process.stdin.flush()
                process.wait(timeout=2)
                return
            except (BrokenPipeError, subprocess.TimeoutExpired):
                pass
        process.kill()


def _build(process: subprocess.Popen, payload: bytes) -> None:
    if process.stdin is None or process.stdout is None:
        raise RuntimeError("Export pipes unavailable")
    process.stdin.write(payload)
    process.stdin.flush()
    result = process.stdout.read(1)
    if result == b"V":
        raise HTTPException(400, "Invalid profile export input.")
    if result == b"L":
        raise HTTPException(413, "This profile is too large for web export. Use the local CLI.")
    if result != b"K":
        raise HTTPException(500, _FAILED)


async def _disconnected(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        continue


async def _wait_for_export(process: subprocess.Popen, payload: bytes, client: Request | None) -> None:
    # The request body has been consumed. Only browser downloads lose their purpose on a
    # disconnected peer. Desktop's host-path export may still be needed after the peer leaves.
    build = asyncio.create_task(run_in_threadpool(_build, process, payload))
    tasks = [build]
    if client is not None:
        tasks.append(asyncio.create_task(_disconnected(client)))
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED, timeout=_MAX_SECONDS)
        if not done:
            raise HTTPException(504, "Profile export timed out.")
        if done - {build}:
            raise HTTPException(499, "Download cancelled.")
        build.result()
    finally:
        if not build.done():
            process.kill()  # releases the blocking pipe read even when the child is stopped
        for task in tasks[1:]:
            task.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(*tasks, return_exceptions=True)


def _launch(target: _Target):
    scratch = tempfile.TemporaryDirectory(prefix="hermes-profile-export-")
    try:
        root = Path(scratch.name).resolve()
        return scratch, root, _start(target, root)
    except BaseException:
        scratch.cleanup()
        raise


@contextlib.asynccontextmanager
async def _archive(request: Request, name: str, extra: dict[str, str], *, download: bool):
    if not _slot.acquire(blocking=False):
        raise HTTPException(429, "Another profile export is in progress.", headers={"Retry-After": "5"})
    try:
        target = await run_in_threadpool(_target, request, name)
        payload = await run_in_threadpool(target.payload, extra)
        # Directory creation and spawning can block. Cancellation must still collect
        # the handle and reap the child, even if it arrives during Popen itself.
        startup = asyncio.create_task(run_in_threadpool(_launch, target))
        ready = False
        try:
            _, root, process = await asyncio.shield(startup)
            await _wait_for_export(process, payload, request if download else None)
            ready = True
            if download:
                await run_in_threadpool(_revalidate, request, target)
            yield target, root / "profile.tar.gz"
        finally:
            with anyio.CancelScope(shield=True):
                scratch, _, process = await startup
                try:
                    await run_in_threadpool(_stop, process, ready)
                finally:
                    await run_in_threadpool(scratch.cleanup)
    finally:
        _slot.release()


def _publish(request: Request, target: _Target, archive: Path, output: str) -> Path:
    if not output:
        try:
            output = str(profiles.get_profile_export_path(target.name))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    base = str(Path(output)).removesuffix(".tar.gz").removesuffix(".tgz")
    destination = Path(f"{base}.tar.gz")
    _revalidate(request, target)
    try:
        os.replace(archive, destination)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        # Scratch and destination can be on separate mounts. Copy only the finished, masked
        # bytes, and retain the original export's fsync + atomic replacement guarantee.
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as sibling:
            try:
                with archive.open("rb") as source:
                    shutil.copyfileobj(source, sibling)
                sibling.flush()
                os.fsync(sibling.fileno())
                sibling.close()
                _revalidate(request, target)
                os.replace(sibling.name, destination)
            finally:
                Path(sibling.name).unlink(missing_ok=True)
    _fsync_parent(str(destination))
    return destination


async def save_archive(request: Request, name: str, output: str, extra: dict[str, str]) -> Path:
    try:
        name = profiles.normalize_profile_name(name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        async with _archive(request, name, extra, download=False) as (target, archive):
            return await run_in_threadpool(_publish, request, target, archive, output)
    except HTTPException:
        raise
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        raise HTTPException(500, _FAILED) from None


class Download(Response):
    """Keep scratch ownership from start of the build through the last ASGI send."""

    def __init__(self, request: Request, name: str, extra: dict[str, str]):
        super().__init__()
        self.request = request
        self.name = name
        self.extra = extra

    async def _stream(self, response, scope, receive, send) -> None:
        async def bounded_send(message):
            # Only limit a single blocked write. A progressing large download can take longer.
            async with asyncio.timeout(_SEND_IDLE_SECONDS):
                await send(message)

        transfer = asyncio.create_task(response(scope, receive, bounded_send))
        disconnected = asyncio.create_task(_disconnected(self.request))
        try:
            done, _ = await asyncio.wait((transfer, disconnected), return_when=asyncio.FIRST_COMPLETED)
            if transfer in done:
                transfer.result()
            else:
                disconnected.result()
        finally:
            # FileResponse must close the archive before either process removes it.
            transfer.cancel()
            disconnected.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.gather(transfer, disconnected, return_exceptions=True)

    async def __call__(self, scope, receive, send):
        streaming = False
        try:
            async with _archive(self.request, self.name, self.extra, download=True) as (target, path):
                response = FileResponse(path, media_type="application/gzip", filename=f"{target.name}.tar.gz",
                                        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
                streaming = True
                await self._stream(response, scope, receive, send)
        except HTTPException:
            raise
        except Exception:
            if streaming:
                raise
            raise HTTPException(500, _FAILED) from None
