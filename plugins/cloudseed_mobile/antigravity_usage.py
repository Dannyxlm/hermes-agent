"""Owner-only Antigravity quota from the host's official ``agy usage --json`` (CloudGauge v1).

A read counts only with a free-use receipt: ``command.name == "usage"``, zero turns and five
strict-integer zero token counters. Anything that is not evidence of a free read (partial output,
an unparseable or changed reply, a nonzero counter) latches ``paused`` and stops polling until an
explicit recheck succeeds. A silent timeout gets one later retry; a second in a row also pauses.
A verified reading is served for at most 20 minutes (carried over while a later read is late or
failed, never once paused), and a window is dropped once its reset time passes.

Metadata reads never spawn ``agy``; only the explicit usage route runs (or awaits) the probe.
Turning ``cloudseed_mobile.antigravity_usage`` off drops all state and fences in-flight probes.
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path

from plugins.cloudseed_mobile import scope
from plugins.cloudseed_mobile.router_meters import finite, iso

PROBE_TIMEOUT = 35
MAX_STDOUT = 512 * 1024
CARRY_OVER = 1200
REFRESH_TTL = 60
REFRESH_RETRY = 15
POOLS = (("gemini", "Gemini"), ("3p", "Claude + GPT"))
_PERIODS = (("5h", "session", "5-hour"), ("weekly", "weekly", "Weekly"))
_COUNTERS = ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens")
_MESSAGES = {
    "unknown": "Antigravity usage has not been loaded.",
    "loading": "Loading Antigravity usage.",
    "delayed": "Antigravity did not answer in time. Showing the last reading.",
    "unavailable": "Antigravity usage is temporarily unavailable.",
    "paused": "Paused: Antigravity's reply was not a verified free usage read. Recheck to resume.",
}
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="antigravity-usage")


class _Malformed(ValueError):
    pass


def _reset(raw, now: float) -> float | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or len(raw) > 64:
        raise _Malformed
    stamp = datetime.fromisoformat(raw)
    if stamp.tzinfo is None:
        raise _Malformed
    return stamp.timestamp()


def parse_pools(doc: dict, now: float) -> list[dict]:
    """Gemini and third-party (Claude + GPT) pools. Disabled buckets and windows whose reset
    already passed are omitted: at exhaustion agy reports a disabled 5h bucket at a nominal 100%."""
    groups = doc["command"]["data"]["groups"]
    buckets: dict[str, dict | None] = {}
    for group in groups:
        for bucket in group["buckets"]:
            bucket_id = bucket["id"]
            if not isinstance(bucket_id, str):
                raise _Malformed
            buckets[bucket_id] = None if bucket_id in buckets else bucket  # ambiguous ids show nothing
    stamp = iso(now)
    pools = []
    for pool, label in POOLS:
        windows = []
        for period, kind, window_label in _PERIODS:
            bucket = buckets.get(f"{pool}-{period}") or {}
            remaining = bucket.get("remaining_fraction")
            if bucket.get("disabled") or bucket.get("window") != period or not finite(remaining):
                continue
            if not 0 <= remaining <= 1:
                continue
            try:
                reset = _reset(bucket.get("reset_time"), now)
            except (ValueError, OverflowError, OSError):
                continue
            if reset is not None and reset <= now:
                continue
            used = round(100.0 - 100.0 * remaining, 3)
            windows.append({"kind": kind, "label": window_label, "used_percent": used,
                            "remaining_percent": round(100 - used, 3),
                            "reset_at": iso(reset) if reset is not None else None,
                            "observed_at": stamp, "detail": None})
        pools.append({"id": pool, "label": label, "windows": windows})
    return pools


def _receipt(doc) -> str:
    """'ok', 'error' (a free read that reported failure) or 'paused' (no free-use receipt)."""
    usage = doc.get("usage") if isinstance(doc, dict) else None
    command = doc.get("command") if isinstance(doc, dict) else None
    if not isinstance(usage, dict) or not isinstance(command, dict) or command.get("name") != "usage":
        return "paused"
    counts = [doc.get("num_turns"), *(usage.get(key) for key in _COUNTERS)]
    if any(type(value) is not int or value != 0 for value in counts):
        return "paused"
    return {"SUCCESS": "ok", "ERROR": "error"}.get(doc.get("status"), "paused")


def run_probe(home: Path) -> tuple[str, list[dict], float]:
    """One bounded read: ``(outcome, pools, observed_at)``, outcome in ok|timeout|paused|unavailable."""
    try:
        proc = subprocess.run(
            [str(home / ".local" / "bin" / "agy"), "usage", "--json"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=home,
            timeout=PROBE_TIMEOUT, check=False,
            env={"HOME": str(home), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
                 "BROWSER": "/usr/bin/false", "AGY_CLI_DISABLE_AUTO_UPDATE": "true"})
    except subprocess.TimeoutExpired as exc:
        # Silence is no receipt either way; even a fragment of an answer stops polling.
        return ("paused" if exc.output else "timeout"), [], time.time()
    except OSError:
        return "unavailable", [], time.time()
    now = time.time()
    if len(proc.stdout) > MAX_STDOUT:
        return "paused", [], now
    try:
        doc = json.loads(proc.stdout)
    except (ValueError, RecursionError):
        return "paused", [], now
    receipt = _receipt(doc)
    if receipt != "ok" or proc.returncode != 0:
        return ("unavailable" if receipt != "paused" else "paused"), [], now
    try:
        return "ok", parse_pools(doc, now), now
    except (KeyError, TypeError, AttributeError, ValueError):  # a changed reply is not a verified read
        return "paused", [], now


def _current(pools: list[dict], now: float) -> list[dict]:
    """Pools with only the windows whose reset is still ahead: after it, the reading is wrong."""
    def ahead(window):
        return window["reset_at"] is None or datetime.fromisoformat(window["reset_at"]).timestamp() > now
    return [{**pool, "windows": [w for w in pool["windows"] if ahead(w)]} for pool in pools]


class _Meter:
    def __init__(self):
        self.lock = threading.RLock()  # a job that settles at submit runs its callback under it
        self.generation = 0
        self.clear()

    def clear(self):
        self.enabled = False
        self.status = "unknown"
        self.paused = False
        self.pools: list[dict] = []
        self.verified_at: float | None = None
        self.outcome_at: float | None = None
        self.finished: float | None = None
        self.silent_timeouts = 0
        self.job: Future | None = None

    def view(self, now: float) -> dict:
        status = self.status
        fresh = self.verified_at is not None and now - self.verified_at <= CARRY_OVER
        if status == "ok" and not fresh:
            status = "unknown"  # an old read is no reading, never a live one
        if status == "unknown" and self.job is not None:
            status = "loading"
        transient = status in ("delayed", "unavailable")
        pools = _current(self.pools, now) if fresh and (status == "ok" or transient) else []
        observed = self.verified_at if pools else None if status in ("unknown", "loading") else self.outcome_at
        return {"status": status, "paused": self.paused, "delayed": transient,
                "refreshing": self.job is not None, "observed_at": iso(observed) if observed else None,
                "message": None if status == "ok" else _MESSAGES[status],
                "pools": json.loads(json.dumps(pools))}

    def apply(self, outcome: str, pools: list[dict], observed: float):
        self.outcome_at = observed
        if outcome == "ok":
            self.status, self.paused, self.silent_timeouts = "ok", False, 0
            self.pools, self.verified_at = pools, observed
            return
        if outcome == "timeout" and not self.paused:
            self.silent_timeouts += 1
            if self.silent_timeouts < 2:
                self.status = "delayed"
                return
        if outcome == "unavailable" and not self.paused:
            self.status, self.silent_timeouts = "unavailable", 0
            return
        # No receipt, a second silent timeout, or a failed recheck while paused.
        self.status, self.paused, self.pools, self.verified_at = "paused", True, [], None


_meters: dict[str, _Meter] = {}
_meters_lock = threading.Lock()


def _meter(home: Path) -> _Meter:
    with _meters_lock:
        return _meters.setdefault(str(home), _Meter())


def view(home: Path, enabled: bool) -> dict | None:
    meter = _meter(home)
    with meter.lock:
        if not enabled:
            if meter.enabled or meter.job is not None:
                meter.generation += 1  # in-flight probes may finish, but never publish
                meter.clear()
            return None
        meter.enabled = True
        return meter.view(time.time())


def _probe(meter: _Meter, generation: int):
    with meter.lock:
        if meter.generation != generation:
            return None  # disabled while queued: never launch agy
    return run_probe(scope.host_home())


def _finish(meter: _Meter, generation: int, future: Future):
    with meter.lock:
        if meter.job is not future:
            return
        meter.job = None
        if meter.generation != generation:
            return
        meter.finished = time.monotonic()
        try:
            result = future.result()
        except Exception:  # health: allow BLE001 -- a crashed probe is an unavailable read, never a 5xx
            result = ("unavailable", [], time.time())
        if result is not None:
            meter.apply(*result)


def refresh(home: Path, enabled: bool, *, force: bool, recheck: bool) -> dict | None:
    """Run (or join) one bounded probe unless paused, fenced or recently read; then the view.

    When ``force`` and ``recheck`` are both False and a verified reading already exists inside
    the retention window, schedule the probe asynchronously (non-blocking SWR) instead of waiting
    up to 35s for the subprocess.
    """
    meter = _meter(home)
    has_warm_reading = False
    with meter.lock:
        if not enabled:
            pass
        else:
            current_view = meter.view(time.time())
            has_warm_reading = bool(current_view and current_view.get("observed_at"))
            if meter.job is None and (recheck or not meter.paused):
                meter.enabled = True
                fence = REFRESH_RETRY if force or recheck else REFRESH_TTL
                if meter.finished is None or time.monotonic() - meter.finished >= fence:
                    generation = meter.generation
                    job = _executor.submit(_probe, meter, generation)
                    meter.job = job
                    job.add_done_callback(lambda f, g=generation: _finish(meter, g, f))
        job, generation = meter.job, meter.generation
    if job is not None and enabled and (force or recheck or not has_warm_reading):
        wait([job], timeout=PROBE_TIMEOUT + 2)
        if job.done():
            _finish(meter, generation, job)  # identity guard makes the callback a no-op afterwards
    return view(home, enabled)
