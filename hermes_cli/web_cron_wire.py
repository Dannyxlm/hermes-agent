"""Static cron JSON fragments with fresh heartbeat and owner observations.

Separates the stable jobs representation (cached per verified principal + profile revision)
from live freshness observations (``scheduler_heartbeat_age_s`` and ``live_execution``) so
RFC 9110 ``If-None-Match`` checks never serve a stale ``heartbeat_age`` inside a ``304``
and never materialize the full JSON body on a matching ``304``.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
import logging
from pathlib import Path
from threading import Lock
from typing import Any, Optional

from fastapi.responses import JSONResponse

from hermes_cli import web_server_cron as io
from hermes_cli.web_server_cron_cache import _stamp, execution_snapshot
from hermes_cli.web_swr_cache import etag_matches_if_none_match, format_etag


@dataclass(frozen=True)
class CronWireSnapshot:
    revision: tuple
    stable_digest: str
    fragments: tuple
    candidates: tuple
    byte_size: int


logger = logging.getLogger(__name__)
_snapshots: OrderedDict[tuple[str, str], CronWireSnapshot] = OrderedDict()
_total_bytes = 0
_lock = Lock()
_MAX_BYTES = 4 * 1024 * 1024
_MAX_ENTRIES = 16


def clear_cron_wire_snapshots() -> None:
    """Drop all cached wire snapshots (called on cron mutations or test resets)."""
    global _total_bytes
    with _lock:
        _snapshots.clear()
        _total_bytes = 0


def _targets(profile):
    requested = (profile or "all").strip()
    names = ([str(item["name"]) for item in io._cron_profile_dicts() if item.get("name")]
             if requested.lower() == "all" else [requested])
    return [io._cron_profile_home(name) for name in names]


def _revision(profile, targets):
    from cron import executions
    stamps = []
    for name, home in targets:
        ledger = (executions.EXECUTIONS_FILE or home / "cron/executions.db").resolve()
        files = [home / "cron/jobs.json", ledger, Path(str(ledger) + "-wal")]
        values = tuple(_stamp(path) for path in files)
        if any(value is None for value in values):
            return None
        stamps.append((name, str(home), str(home.resolve()), str(ledger), values))
    return (profile or "all").strip().lower(), tuple(stamps)


def _job_fragments(job):
    text = JSONResponse(content=job).body.decode()
    decoder = json.JSONDecoder()
    cursor, start = 1, 0
    fragments = []
    while text[cursor] != "}":
        key, colon = decoder.raw_decode(text, cursor)
        value_start = colon + 1
        _value, end = decoder.raw_decode(text, value_start)
        if key in {"live_execution", "scheduler_heartbeat_age_s"}:
            fragments.extend((text[start:value_start].encode(), (key, job["profile"], job.get("id", ""))))
            start = end
        cursor = end + (text[end] == ",")
    fragments.append(text[start:].encode())
    return fragments


def _compute_stable_digest(revision: tuple, fragments: tuple) -> str:
    h = hashlib.blake2b(digest_size=12)
    h.update(repr(revision).encode("utf-8", "surrogateescape"))
    for part in fragments:
        if isinstance(part, bytes):
            h.update(b"B:")
            h.update(part)
        else:
            h.update(b"P:")
            h.update(repr(part).encode("utf-8", "surrogateescape"))
    return h.hexdigest()


def _build(revision, targets, jobs) -> Optional[CronWireSnapshot]:
    fragments = [b"["]
    candidates = []
    for index, job in enumerate(jobs):
        if index:
            fragments.append(b",")
        fragments.extend(_job_fragments(job))
    fragments.append(b"]")
    for name, home in targets:
        ids = [job.get("id", "") for job in jobs if job.get("profile") == name]
        with io._cron_store_scope(home):
            _latest, rows = execution_snapshot(ids)
        candidates.append((name, json.dumps(rows).encode()))
    size = sum(len(part) for part in fragments if isinstance(part, bytes)) + sum(len(raw) for _, raw in candidates)
    if size > _MAX_BYTES:
        return None
    frag_tuple = tuple(fragments)
    stable_digest = _compute_stable_digest(revision, frag_tuple)
    return CronWireSnapshot(revision, stable_digest, frag_tuple, tuple(candidates), size)


def _store_snapshot(cache_key: tuple[str, str], candidate: CronWireSnapshot) -> None:
    global _total_bytes
    with _lock:
        old = _snapshots.pop(cache_key, None)
        if old is not None:
            _total_bytes -= old.byte_size
        _snapshots[cache_key] = candidate
        _total_bytes += candidate.byte_size
        while (_total_bytes > _MAX_BYTES or len(_snapshots) > _MAX_ENTRIES) and _snapshots:
            _, evicted = _snapshots.popitem(last=False)
            _total_bytes -= evicted.byte_size


def _collect_observations(snapshot: CronWireSnapshot, targets) -> dict[tuple[str, str, str], bytes]:
    from cron import executions
    from cron import jobs as store
    observations: dict[tuple[str, str, str], bytes] = {}
    for name, home in targets:
        with io._cron_store_scope(home):
            age = store.get_ticker_heartbeat_age()
        observations[("scheduler_heartbeat_age_s", name, "")] = bytes(JSONResponse(content=age).body)
    for name, raw in snapshot.candidates:
        rows = json.loads(raw)
        for job_id, row in executions.filter_live_execution_rows(rows).items():
            observations[("live_execution", name, job_id)] = bytes(JSONResponse(content=row).body)
    return observations


def _observations_from_jobs(jobs: list[dict[str, Any]], targets) -> dict[tuple[str, str, str], bytes]:
    from cron import jobs as store
    observations: dict[tuple[str, str, str], bytes] = {}
    seen_profiles: set[str] = set()
    for job in jobs:
        prof = str(job.get("profile") or "")
        if prof and prof not in seen_profiles:
            seen_profiles.add(prof)
            observations[("scheduler_heartbeat_age_s", prof, "")] = bytes(
                JSONResponse(content=job.get("scheduler_heartbeat_age_s")).body
            )
        live = job.get("live_execution")
        if live is not None:
            observations[("live_execution", prof, str(job.get("id") or ""))] = bytes(
                JSONResponse(content=live).body
            )
    for name, home in targets:
        key = ("scheduler_heartbeat_age_s", name, "")
        if key not in observations:
            with io._cron_store_scope(home):
                age = store.get_ticker_heartbeat_age()
            observations[key] = bytes(JSONResponse(content=age).body)
    return observations


def _observation_digest(observations: dict[tuple[str, str, str], bytes]) -> str:
    h = hashlib.blake2b(digest_size=10)
    for key in sorted(observations):
        h.update(repr(key).encode("utf-8", "surrogateescape"))
        h.update(b"=")
        h.update(observations[key])
        h.update(b"\0")
    return h.hexdigest()


def _render_from_observations(snapshot: CronWireSnapshot, observations: dict[tuple[str, str, str], bytes]) -> bytes:
    return b"".join(
        part if isinstance(part, bytes) else observations.get(
            (part[0], part[1], "" if part[0] == "scheduler_heartbeat_age_s" else part[2]), b"null"
        )
        for part in snapshot.fragments
    )


def _render(snapshot: CronWireSnapshot, targets) -> bytes:
    return _render_from_observations(snapshot, _collect_observations(snapshot, targets))


def cron_jobs_conditional(
    profile: str,
    build,
    *,
    if_none_match: str = "",
    principal_id: str = "",
    encoding: str = "",
) -> tuple[Optional[bytes], str]:
    """Return ``(body_or_none_for_304, etag)`` with separate stable + freshness-observation ETag."""
    targets = _targets(profile)
    before = _revision(profile, targets)
    cache_key = (principal_id, (profile or "all").strip().lower())
    with _lock:
        saved = _snapshots.get(cache_key)
        if saved is not None:
            _snapshots.move_to_end(cache_key)
    if before is not None and saved is not None and saved.revision == before:
        try:
            observations = _collect_observations(saved, targets)
            etag = format_etag(
                f"{saved.stable_digest}.{_observation_digest(observations)}",
                weak=True,
                encoding=encoding,
            )
            if etag_matches_if_none_match(etag, if_none_match, weak_comparison=True):
                return None, etag
            return _render_from_observations(saved, observations), etag
        except Exception:
            logger.debug("Cron observation unavailable; rebuilding through the list fallback", exc_info=True)

    failures: list[Any] = []
    jobs = build(profile, failures=failures)
    candidate: Optional[CronWireSnapshot] = None
    if before is not None and not failures:
        try:
            candidate = _build(before, targets, jobs)
        except Exception:
            logger.debug("Cron response reuse unavailable", exc_info=True)
            candidate = None
        if candidate is not None and before == _revision(profile, targets):
            _store_snapshot(cache_key, candidate)
        else:
            candidate = None

    body = bytes(JSONResponse(content=jobs).body)
    if candidate is not None:
        observations = _observations_from_jobs(jobs, targets)
        etag = format_etag(
            f"{candidate.stable_digest}.{_observation_digest(observations)}",
            weak=True,
            encoding=encoding,
        )
    else:
        etag = format_etag(hashlib.blake2b(body, digest_size=16).hexdigest(), weak=True, encoding=encoding)
    if etag_matches_if_none_match(etag, if_none_match, weak_comparison=True):
        return None, etag
    return body, etag


def cron_jobs_body(profile, build):
    """Backward-compatible wrapper returning unconditional rendered JSON bytes."""
    body, _etag = cron_jobs_conditional(profile, build)
    return body if body is not None else b"[]"
