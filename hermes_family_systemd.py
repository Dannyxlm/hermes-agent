"""Bounded, cached systemd metadata. Call only from Family's blocking snapshot workers."""
from concurrent.futures import Future
import os
import re
import subprocess
import threading
import time

_PROPERTIES = "Id,LoadState,ActiveState,SubState,Result,ExecMainStatus,Description"
_PROBE_TIMEOUT = 2
_SIGNAL_TTL = 2
_cache = {}
_pending = {}
_cache_lock = threading.Lock()


def _read_units(units, env):
    try:
        result = subprocess.run(["systemctl", "show", "--property=" + _PROPERTIES, "--", *units],
                                env=env, capture_output=True, text=True, timeout=_PROBE_TIMEOUT, check=False)
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return {}
    signals = {}
    for block in result.stdout.split("\n\n"):
        row = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if row.get("LoadState") == "not-found":
            continue
        unit = row.get("Id")
        if not unit:
            continue
        active = row.get("ActiveState")
        signal = {"command": row.get("Description"), "can_stop": False}
        if active in {"active", "activating", "deactivating"}:
            signal["running"] = True
        elif active == "failed":
            signal.update(running=False, terminal_cause="error")
            try:
                signal["exit_code"] = int(row.get("ExecMainStatus", ""))
            except ValueError:
                pass
        else:
            continue
        signals[unit] = signal
    return signals


def _sample_units(units, env):
    """Reserve misses together, then let independent batches run concurrently."""
    manager = (env.get("PATH", os.defpath), env.get("DBUS_SYSTEM_BUS_ADDRESS"), env.get("SYSTEMD_BUS_ADDRESS"))
    samples, owned, waiting = {}, {}, {}
    deadline = time.monotonic() + _PROBE_TIMEOUT
    with _cache_lock:
        now = time.monotonic()
        for key in list(_cache):
            if _cache[key][0] <= now:
                del _cache[key]
        for unit in units:
            key = manager, unit
            if key in _cache:
                samples[unit] = _cache[key]
            elif key in _pending:
                waiting[unit] = _pending[key]
            else:
                owned[unit] = _pending[key] = Future()

    if owned:
        try:
            signals = _read_units(list(owned), env)
            expires = time.monotonic() + _SIGNAL_TTL
            for unit in owned:
                samples[unit] = (expires, signals.get(unit) or signals.get(unit + ".service") or {})
        finally:
            with _cache_lock:
                for unit in owned:
                    del _pending[manager, unit]
                    if unit in samples:
                        _cache[manager, unit] = samples[unit]
            for unit, future in owned.items():
                future.set_result(samples.get(unit, (0, {})))
    # The deadline covers the whole poll, even if the caller shares only
    # part of another batch. A stalled probe never extends a previous signal.
    for unit, future in waiting.items():
        try:
            samples[unit] = future.result(timeout=max(0, deadline - time.monotonic()))
        except TimeoutError:
            continue
    now = time.monotonic()
    return {unit: signal for unit, (expires, signal) in samples.items() if signal and expires > now}


def systemd_signals(profiles):
    refs = sorted({(profile, row["backend_ref"]) for profile, snapshot in profiles.items()
                   for row in snapshot.launches if row["kind"] == "process" and row.get("finished_at") is None
                   and isinstance(row.get("backend_ref"), str) and row["backend_ref"].startswith("systemd:")})[:50]
    refs = [(p, ref) for p, ref in refs if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_:@.-]{0,249}", ref[8:])]
    if not refs:
        return {}
    from terminal_backends.local import hermes_subprocess_env
    signals = _sample_units(sorted({ref[8:] for _, ref in refs}), hermes_subprocess_env())
    return {(p, ref): dict(signals[ref[8:]]) for p, ref in refs if ref[8:] in signals}
