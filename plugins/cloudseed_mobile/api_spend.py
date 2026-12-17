"""Owner-only month-to-date API spend and local call counts (CloudGauge v1).

Organizations are opt-in, generic config under ``cloudseed_mobile.api_spend_orgs`` (read raw, so
no ``${VAR}`` is ever expanded into a label). Each names the environment variable that holds an
OpenAI admin key, or a 1Password reference file resolved only inside ``op run``. Secrets are read
through the profile's secret scope on the request thread and reach ``/usr/bin/curl`` only through
its environment (``--variable`` / ``--expand-header``): never argv, logs, exceptions or responses.

Spend comes from the official Costs API as contiguous UTC days summed in ``Decimal``; today's
bucket is provisional and optional. Any failed, partial or unverifiable read is ``unavailable``,
never $0. A secondary organization must answer with its own ``openai-organization`` header (and,
with ``verify_key_env``, the same one that key's ``/v1/models`` answers with).
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from plugins.cloudseed_mobile.router_meters import finite, iso

CACHE_TTL = 900
REFRESH_RETRY = 15
# The Costs API has been measured answering in 0.6-8.7s; a tighter cap reports healthy orgs as unknown.
CURL_MAX_TIME = 15
ROUTE_WAIT = 30
MAX_ORGS = 6
MAX_REPLY = 512 * 1024
CURL = "/usr/bin/curl"
COSTS_URL = ("https://api.openai.com/v1/organization/costs?start_time={start}&end_time={end}"
             "&bucket_width=1d&limit=31")
MODELS_URL = "https://api.openai.com/v1/models"
_BEARER = "CLOUDGAUGE_BEARER"  # fixed child variable: config never names what curl reads
_ORG_ID = re.compile(r"(?!sk-)[a-z][a-z0-9-]{0,39}")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_OP_REFERENCE = re.compile(r"op://[a-z0-9]{26}/[a-z0-9]{26}/credential")
_ORG_HEADER = re.compile(rb"[a-z0-9_-]{1,128}")
_SECRET = re.compile(r"[\x21-\x7e]{1,1024}")
_COST_FIELDS = {"has_more", "next_page", "data", "start_time", "end_time", "results", "amount", "currency", "value"}
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="api-spend")


@dataclass(frozen=True)
class Org:
    id: str
    label: str
    family: str
    admin_key_env: str
    admin_key_ref_file: str | None = None
    verify_key_env: str | None = None


@dataclass(frozen=True)
class _Credentials:
    """What one refresh may use. Holds secrets, so nothing here is ever printed."""
    org: Org
    key: str | None = field(default=None, repr=False)
    reference: str | None = field(default=None, repr=False)
    verify: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class _OnePassword:
    binary: Path
    token: str = field(repr=False)


def _env_name(value) -> bool:
    return isinstance(value, str) and _ENV_NAME.fullmatch(value) is not None


def parse_orgs(raw) -> tuple[Org, ...]:
    """Valid entries of ``cloudseed_mobile.api_spend_orgs``; the first one is the primary org."""
    from plugins.cloudseed_mobile.account_render import _valid_display_label
    if not isinstance(raw, list):
        return ()
    orgs: list[Org] = []
    for item in raw[:MAX_ORGS]:
        if not isinstance(item, dict):
            continue
        org_id, label, ref, verify = item.get("id"), item.get("label"), item.get("admin_key_ref_file"), item.get("verify_key_env")
        if (item.get("family") != "openai" or not isinstance(org_id, str) or not _ORG_ID.fullmatch(org_id)
                or any(org.id == org_id for org in orgs) or not _valid_display_label(label)
                or not _env_name(item.get("admin_key_env"))
                or (ref is not None and (not isinstance(ref, str) or not 0 < len(ref) <= 1024))
                or (verify is not None and not _env_name(verify))):
            continue
        orgs.append(Org(org_id, label.strip(), "openai", item["admin_key_env"], ref, verify))
    return tuple(orgs)


def read_reference(raw: str, host_home: Path) -> str | None:
    """A 1Password reference from an owner-only file under the account's ``~/.config``, or None."""
    if raw.startswith("~/"):
        path = host_home / raw[2:]
    elif os.path.isabs(raw):
        path = Path(raw)
    else:
        return None
    path = Path(os.path.normpath(path))
    try:
        if not path.resolve(strict=True).is_relative_to((host_home / ".config").resolve(strict=True)):
            return None
        owner = os.getuid() if hasattr(os, "getuid") else None  # windows-footgun: ok (gated; no owner check there, so refuse)
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_CLOEXEC", 0))
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or owner is None or info.st_uid != owner
                    or stat.S_IMODE(info.st_mode) & 0o177 or info.st_size >= 160):
                return None
            text = stream.read(160).decode("ascii").strip()
    except (OSError, ValueError):
        return None
    return text if _OP_REFERENCE.fullmatch(text) else None


def _secret(name: str | None) -> str | None:
    from agent.secret_scope import UnscopedSecretError, get_secret
    if not name:
        return None
    try:
        value = (get_secret(name) or "").strip()
    except UnscopedSecretError:
        return None
    return value if _SECRET.fullmatch(value) else None


def _onepassword(cfg: dict) -> _OnePassword | None:
    """Hermes's own 1Password settings (``secrets.onepassword``, else ``vault.onepassword``): the
    pinned ``binary_path`` and the variable holding the service-account token."""
    for section in ("secrets", "vault"):
        parent = cfg.get(section) if isinstance(cfg, dict) else None
        settings = parent.get("onepassword") if isinstance(parent, dict) else None
        if not isinstance(settings, dict):
            continue
        binary, token_env = settings.get("binary_path"), settings.get("service_account_token_env") or "OP_SERVICE_ACCOUNT_TOKEN"
        if isinstance(binary, str) and os.path.isabs(binary) and os.access(binary, os.X_OK) and _env_name(token_env):
            if token := _secret(token_env):
                return _OnePassword(Path(binary), token)
    return None


def credentials(orgs: tuple[Org, ...], cfg: dict, host_home: Path) -> tuple[list[_Credentials], _OnePassword | None]:
    plans = []
    for org in orgs:
        key = _secret(org.admin_key_env)
        reference = read_reference(org.admin_key_ref_file, host_home) if not key and org.admin_key_ref_file else None
        plans.append(_Credentials(org, key, reference, _secret(org.verify_key_env)))
    return plans, (_onepassword(cfg) if any(plan.reference for plan in plans) else None)


def _cost_fields(obj: dict) -> dict:
    return {name: bool(value) if name == "next_page" else value for name, value in obj.items() if name in _COST_FIELDS}


def _call(url: str, *, key: str | None = None, reference: str | None = None, op: _OnePassword | None = None,
          host_home: Path | None = None, verify_only: bool = False) -> tuple[dict | None, bytes]:
    """One bounded HTTPS GET: ``(parsed costs or None, lowercase openai-organization header)``."""
    argv = [CURL, "-q", "--proto", "=https", "--noproxy", "*", "--fail", "--silent", "--max-time", str(CURL_MAX_TIME),
            "--max-filesize", "450000", "--variable", "%" + _BEARER,
            "--expand-header", "Authorization: Bearer {{" + _BEARER + "}}",
            *(["--output", "/dev/null"] if verify_only else []),
            "--write-out", "\n%header{openai-organization}", url]
    if reference is not None and op is not None:
        argv = [str(op.binary), "run", "--", "/usr/bin/env", "-u", "OP_SERVICE_ACCOUNT_TOKEN", *argv]
        env = {"HOME": str(host_home), "PATH": "/usr/bin:/bin", _BEARER: reference, "OP_SERVICE_ACCOUNT_TOKEN": op.token}
    elif key is not None:
        env = {"PATH": "/usr/bin:/bin", _BEARER: key}
    else:
        return None, b""
    try:
        proc = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=CURL_MAX_TIME + (8 if reference else 3), check=True)
    except (OSError, ValueError, subprocess.SubprocessError):  # carries argv and body only, never secrets
        return None, b""
    if len(proc.stdout) > MAX_REPLY:
        return None, b""
    body, _, organization = proc.stdout.rpartition(b"\n")
    organization = organization.strip().lower()
    organization = organization if _ORG_HEADER.fullmatch(organization) else b""
    if verify_only:
        return None, organization
    try:
        return json.loads(body, object_hook=_cost_fields), organization
    except (ValueError, RecursionError):
        return None, organization


def cost_total(days, start: int, end: int) -> Decimal | None:
    """Exact USD over contiguous UTC days ``[start, end)``; any gap or odd bucket makes it unknown."""
    if start >= end:
        return None
    expected = start
    total = Decimal(0)
    try:
        for day in sorted(days, key=lambda d: d["start_time"]):
            if (day["start_time"] != expected or type(day["end_time"]) is not int
                    or day["end_time"] != expected + 86400 or not isinstance(day["results"], list)):
                return None
            expected += 86400
            for result in day["results"]:
                amount = result["amount"]
                if amount["currency"].lower() != "usd" or not finite(amount["value"]):
                    return None
                total += Decimal(str(amount["value"]))
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None
    return total if expected == end and abs(total) < 10**10 else None


def organization_cost(report, start: int, midnight: int) -> tuple[float | None, float | None]:
    """``(month_to_date_usd, today_usd)``. Today's posted charges are provisional: never a
    prerequisite for the completed days, or the other way round."""
    if (not isinstance(report, dict) or report.get("has_more") is not False or report.get("next_page")
            or not isinstance(report.get("data"), list)):
        return None, None
    complete_days, current_day = [], []
    for day in report["data"]:
        stamp = day.get("start_time") if isinstance(day, dict) else None
        if type(stamp) is not int or not start <= stamp <= midnight or (stamp - start) % 86400:
            return None, None
        (current_day if stamp == midnight else complete_days).append(day)
    complete = cost_total(complete_days, start, midnight)
    today = cost_total(current_day, midnight, midnight + 86400)
    total = complete
    if today is not None and (complete is not None or start == midnight):
        total = today if complete is None else complete + today
    return (float(total) if total is not None and abs(total) < 10**10 else None,
            float(today) if today is not None else None)


def local_activity(db_path: Path, providers: list[str], start: float, end: float) -> dict | None:
    """``{provider: (calls, input_tokens, output_tokens)}`` from this home's usage events, read-only."""
    from hermes_state import read_only_db_uri
    placeholders = ",".join("?" for _ in providers)
    try:
        db = sqlite3.connect(read_only_db_uri(db_path), uri=True, timeout=1.5)  # health: allow HX015 -- connect_tracked is not plugin API; query_only read, closed before return
    except sqlite3.Error:
        return None
    try:
        db.execute("PRAGMA query_only=1")
        deadline = time.monotonic() + 4
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
        rows = db.execute(
            "SELECT provider, SUM(api_call_count), SUM(input_tokens), SUM(output_tokens) FROM usage_events "
            f"WHERE occurred_at >= ? AND occurred_at < ? AND provider IN ({placeholders}) GROUP BY provider",
            (start, end, *providers)).fetchall()
    except sqlite3.Error:
        return None
    finally:
        db.close()
    return {provider: (calls, ins, outs) for provider, calls, ins, outs in rows
            if all(type(n) is int and 0 <= n < 2**60 for n in (calls, ins, outs))}


def _org_row(org: Org, status: str, usd=None, today=None, through=None) -> dict:
    return {"id": org.id, "label": org.label, "family": org.family, "status": status,
            "usd": usd, "today_usd": today, "through": through}


def _window(now: float) -> tuple[int, int]:
    day = datetime.fromtimestamp(now, UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(day.replace(day=1).timestamp()), int(day.timestamp())


def _verified(index: int, plan: _Credentials, header: bytes, primary: bytes, accepted: set, check: Future | None) -> bool:
    """A secondary org must be a distinct organization, and the one its verify key belongs to.
    Without a verify key, distinct from the primary is the only check, so the primary must answer."""
    if index == 0:
        return True
    if not header or header == primary or header in accepted:
        return False
    if not plan.org.verify_key_env:
        return bool(primary)
    return check is not None and check.result()[1] == header


def collect(plans: list[_Credentials], op: _OnePassword | None, host_home: Path,
            accounts: list[dict], db_path: Path, now: float) -> dict:
    """One report for the UTC day of ``now``, the requesting call's clock, so a collection that
    finishes after midnight still answers the request that started it."""
    start, midnight = _window(now)
    url = COSTS_URL.format(start=start, end=midnight + 86400)
    with ThreadPoolExecutor(max_workers=2 * len(plans) + 1, thread_name_prefix="api-spend-read") as pool:
        costs = [pool.submit(_call, url, key=plan.key, reference=plan.reference, op=op, host_home=host_home)
                 if plan.key or (plan.reference and op) else None for plan in plans]
        checks = [pool.submit(_call, MODELS_URL, key=plan.verify, verify_only=True)
                  if index and plan.verify and costs[index] else None for index, plan in enumerate(plans)]
        activity = pool.submit(local_activity, db_path, [a["id"] for a in accounts] + ["openrouter"], start, now)
    orgs, accepted, primary = [], set(), b""
    for index, plan in enumerate(plans):
        future = costs[index]
        if future is None:
            orgs.append(_org_row(plan.org, "unavailable" if plan.reference else "needs_admin_key"))
            continue
        report, header = future.result()
        primary = header if index == 0 else primary
        usd, today = organization_cost(report, start, midnight)
        # Today's provisional bucket alone is not month-to-date spend.
        if usd is None or not _verified(index, plan, header, primary, accepted, checks[index]):
            orgs.append(_org_row(plan.org, "unavailable"))
            continue
        accepted.add(header)
        through = now if today is not None else midnight
        orgs.append(_org_row(plan.org, "reported", usd, today, iso(through)))
    counts = activity.result()
    routes = [dict(account) for account in accounts] + (
        [{"id": "openrouter", "label": "OpenRouter", "family": "openrouter"}]
        if counts and counts.get("openrouter", (0,))[0] > 0 else [])
    for route in routes:
        calls, ins, outs = (counts or {}).get(route["id"], (0, 0, 0)) if counts is not None else (None, None, None)
        route.update(calls=calls, input_tokens=ins, output_tokens=outs)
    reported = sum(org["status"] == "reported" for org in orgs)
    status = ("ok" if reported == len(orgs) else "unavailable" if not reported else "partial")
    if orgs and all(org["status"] == "needs_admin_key" for org in orgs):
        status = "needs_admin_key"
    return {"status": status, "as_of": iso(now), "period_start": iso(start), "orgs": orgs,
            "activity_available": counts is not None, "routes": routes}


class _Cache:
    def __init__(self):
        self.lock = threading.RLock()  # a job that settles at submit runs its callback under it
        self.key: str | None = None
        self.value: dict | None = None
        self.fetched = 0.0
        self.day = 0
        self.job: Future | None = None
        self.job_scope: tuple[str, int] = ("", 0)  # (config key, UTC day) the running job reports for


_caches: dict[str, _Cache] = {}
_caches_lock = threading.Lock()


def _cache(home: Path) -> _Cache:
    with _caches_lock:
        return _caches.setdefault(str(home), _Cache())


def config_key(orgs: tuple[Org, ...], accounts: list[dict]) -> str:
    return hashlib.sha256(json.dumps([[list(vars(org).values()) for org in orgs], accounts],
                                     sort_keys=True).encode()).hexdigest()


def cached(home: Path, key: str, now: float, *, max_age: float = CACHE_TTL) -> dict | None:
    """The last report for this exact configuration, if young enough and from today (UTC)."""
    entry = _cache(home)
    with entry.lock:
        if (entry.value is None or entry.key != key or entry.day != _window(now)[1]
                or time.monotonic() - entry.fetched >= max_age):
            return None
        return copy.deepcopy(entry.value)


def _finish(entry: _Cache, future: Future):
    with entry.lock:
        if entry.job is not future:
            return
        entry.job = None
        key, day = entry.job_scope
        try:
            value = future.result()
        except Exception:  # health: allow BLE001 -- a crashed read keeps the previous report; never a 5xx
            return
        entry.key, entry.value, entry.fetched, entry.day = key, value, time.monotonic(), day


def refresh(home: Path, key: str, make_job, *, force: bool) -> dict | None:
    """Return a fresh-enough report, running (or joining) one bounded collection if needed.
    ``make_job(now)`` runs on the request thread only when a collection starts, and returns the
    zero-argument collection (credentials already resolved) for the worker, reporting for ``now``."""
    now = time.time()
    entry = _cache(home)
    with entry.lock:
        if cached(home, key, now, max_age=REFRESH_RETRY if force else CACHE_TTL) is None and entry.job is None:
            entry.job_scope = (key, _window(now)[1])
            future = _executor.submit(make_job(now))
            entry.job = future
            future.add_done_callback(lambda f: _finish(entry, f))
        future = entry.job
    if future is not None:
        wait([future], timeout=ROUTE_WAIT)
        if future.done():
            _finish(entry, future)  # identity guard makes the callback a no-op afterwards
    return cached(home, key, now)
