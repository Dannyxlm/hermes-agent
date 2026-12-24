"""Synthetic before/after benchmark: full garbage collections, the event-loop stalls they cause, and RSS.

Usage: PYTHONPATH=<worktree> <release python> scripts/bench_wave1a_gc_and_loop.py [--rounds 2] [--json PATH]

``before``  collector on while the heap is built, thresholds (2000, 10, 50), one freeze after the start, an idle
            collection that thaws the whole heap.
``after``   the shipped code: ``pause_boot_gc`` + ``start_gc_tuning`` + the event-loop watchdog that refreezes after a
            slow full collection, and ``trim_memory_when_idle``.

Both run the same workload, each round in a fresh process: build a start-up heap, then run turns on a worker thread
while an event loop ticks on the main one. A turn leaves messages behind (the live sessions), drops others, closes the
oldest session, and leaves a few reference cycles that die with it. The default live sessions stay below the growth
at which refreezing stops until an idle thaw (``mem_trim.FULL_THAW_RSS_DELTA_KIB``); ``--live-turns 15`` crosses it. Pauses are given in wall time, which is what stalls
the loop and grows with the machine's load, and in CPU time of the collecting thread, which compares runs made under
different loads. Touches no Hermes home, database or network.
"""
import argparse
import asyncio
from collections import deque
import gc
import json
import logging
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import time

THRESHOLDS = (2000, 10, 50)
MODES = ("before", "after")
TICK_S = 0.005


def percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(share * (len(ordered) - 1)))] if ordered else 0.0


def messages(count: int) -> list:
    """About ``count`` objects the collector has to walk, shaped like a transcript."""
    return [{"role": "tool", "content": [i, "x"]} for i in range(count // 2)]


class Cycle:
    def __init__(self, payload):
        self.me, self.payload = self, payload


class FullCollections:
    """Times every full collection from inside the collector."""

    def __init__(self):
        self.pauses, self._started = [], (0.0, 0.0)
        gc.callbacks.append(self._on_gc)

    def _on_gc(self, phase, info):
        if info["generation"] != 2:
            return
        if phase == "start":
            self._started = time.perf_counter(), time.thread_time()
        else:
            self.pauses.append(((time.perf_counter() - self._started[0]) * 1000,
                                (time.thread_time() - self._started[1]) * 1000))

    def take(self) -> list[tuple[float, float]]:
        taken, self.pauses = self.pauses, []
        return taken


def rss_mb() -> float:
    from hermes_cli.mem_trim import collect_memory_snapshot
    return (collect_memory_snapshot()["rss_kib"] or 0) / 1024


async def serve(args, lags: list[float]) -> None:
    """Ticks the event loop while the turns run on another thread, as gateway turns do."""
    from agent.review_idle_queue import QUEUE

    sessions: deque = deque(maxlen=args.live_turns)

    def turn():
        QUEUE.note_turn_started()
        try:
            sessions.append((messages(args.turn_objects), Cycle(messages(args.turn_objects // 50))))
            for _ in range(4):
                messages(args.turn_objects // 4)
        finally:
            QUEUE.note_turn_finished()

    async def tick():
        while True:
            due = time.perf_counter() + TICK_S
            await asyncio.sleep(TICK_S)
            lags.append((time.perf_counter() - due) * 1000)

    ticker = asyncio.create_task(tick())
    for _ in range(args.turns):
        await asyncio.to_thread(turn)
        await asyncio.sleep(args.gap)
    ticker.cancel()
    args.kept = sessions  # still alive for the idle collection


def run_mode(args) -> dict:
    from agent.review_idle_queue import QUEUE
    from gateway.gc_tuning import GCSettings, pause_boot_gc, start_gc_tuning
    from hermes_cli import mem_trim, route_metrics

    tuned, full, lags = args.mode == "after", FullCollections(), []
    quiet_log = logging.getLogger("bench")
    quiet_log.disabled = True
    if tuned:
        pause_boot_gc()
    started = time.perf_counter()
    heap = messages(args.boot_objects)
    boot_s, boot = time.perf_counter() - started, full.take()
    if tuned:
        start_gc_tuning(GCSettings(thresholds=THRESHOLDS), log=quiet_log)
    else:
        gc.set_threshold(*THRESHOLDS)
        mem_trim.freeze_heap()
    freeze = full.take()

    async def main():
        stop_timing = route_metrics.GC_PAUSES.install()
        stop_watchdog = route_metrics.install_event_loop_lag_monitor(
            asyncio.get_running_loop(), interval_s=route_metrics.EVENT_LOOP_LAG_WATCHDOG_INTERVAL_S,
            warn_threshold_s=route_metrics.EVENT_LOOP_LAG_WATCHDOG_WARN_S, logger=quiet_log, capture_stack=True,
            metrics=route_metrics.RouteMetrics(role="bench"), role="bench")
        try:
            await serve(args, lags)
        finally:
            stop_watchdog()
            stop_timing()

    asyncio.run(main())
    turns, rss_turns, refreezes = full.take(), rss_mb(), mem_trim.refreeze_status()[0]
    QUEUE._now = lambda: time.monotonic() + mem_trim.IDLE_COLLECT_AFTER_SECONDS  # the quiet period, without the wait
    if tuned:
        mem_trim.trim_memory_when_idle(reason="bench")
    else:
        mem_trim._collect_garbage()
        mem_trim.trim_memory(force=True, reason="bench", collect=False)
    return {"boot_s": boot_s, "boot": boot, "freeze": freeze, "turns": turns, "lags": lags, "idle": full.take(),
            "refreezes": refreezes, "rss_turns_mb": rss_turns, "rss_idle_mb": rss_mb(), "heap": len(heap)}


def spawn(mode: str, home: str) -> dict:
    """One mode in a fresh process: a collector's history cannot be reset. ``home`` keeps the config out of it."""
    command = [sys.executable, __file__, *sys.argv[1:], "--mode", mode]
    done = subprocess.run(command, env={**os.environ, "HERMES_HOME": home}, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, text=True, check=True, timeout=600)
    return json.loads(done.stdout.splitlines()[-1])


def summary(runs: list[dict]) -> dict:
    def pauses(phase):
        found = [pause for run in runs for pause in run[phase]]
        return {"count": len(found) / len(runs), "total_ms": sum(wall for wall, _cpu in found) / len(runs),
                **{f"{clock}_{name}": percentile([pause[i] for pause in found], share)
                   for i, clock in enumerate(("wall", "cpu"))
                   for name, share in (("p50", 0.5), ("p95", 0.95), ("max", 1.0))}}

    lags = [lag for run in runs for lag in run["lags"]]
    return {
        "boot": pauses("boot"), "freeze": pauses("freeze"), "turns": pauses("turns"), "idle": pauses("idle"),
        "boot_s": min(run["boot_s"] for run in runs), "refreezes": sum(run["refreezes"] for run in runs) / len(runs),
        "loop_lag": {"p50": percentile(lags, 0.5), "p99": percentile(lags, 0.99), "max": max(lags),
                     "over_100ms": sum(lag >= 100 for lag in lags) / len(runs)},
        "rss_turns_mb": max(run["rss_turns_mb"] for run in runs), "rss_idle_mb": max(run["rss_idle_mb"] for run in runs),
    }


def report(result: dict) -> None:
    def row(label, pick, unit="ms"):
        old, new = (pick(result[mode]) for mode in MODES)
        print(f"{label:<44}{old:>12.1f}{new:>12.1f}  {unit}")

    print(f"{'':<44}{'before':>12}{'after':>12}")
    row("start: build the heap (best round)", lambda r: r["boot_s"] * 1000)
    row("start: full collections per round", lambda r: r["boot"]["count"], "")
    row("start: stopped in them, per round", lambda r: r["boot"]["total_ms"])
    row("start: the freeze itself (cpu max)", lambda r: r["freeze"]["cpu_max"])
    row("turns: full collections per round", lambda r: r["turns"]["count"], "")
    for clock in ("wall", "cpu"):
        for name in ("p50", "p95", "max"):
            row(f"turns: gen-2 pause {name} ({clock})", lambda r, key=f"{clock}_{name}": r["turns"][key])
    row("turns: refreezes per round", lambda r: r["refreezes"], "")
    for name in ("p50", "p99", "max"):
        row(f"event loop: tick late by {name}", lambda r, key=name: r["loop_lag"][key])
    row("event loop: ticks late by 100 ms or more", lambda r: r["loop_lag"]["over_100ms"], "per round")
    row("idle: full collection (wall max)", lambda r: r["idle"]["wall_max"])
    row("idle: full collection (cpu max)", lambda r: r["idle"]["cpu_max"])
    row("RSS after the turns", lambda r: r["rss_turns_mb"], "MiB")
    row("RSS after the idle trim", lambda r: r["rss_idle_mb"], "MiB")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rounds", type=int, default=2, help="fresh processes per mode")
    parser.add_argument("--boot-objects", type=int, default=1_200_000)
    parser.add_argument("--turns", type=int, default=80)
    parser.add_argument("--turn-objects", type=int, default=100_000, help="kept by each turn")
    parser.add_argument("--live-turns", type=int, default=10, help="turns whose messages stay alive")
    parser.add_argument("--gap", type=float, default=0.12, help="seconds between two turns")
    parser.add_argument("--json", type=Path, help="also write settings and results here")
    parser.add_argument("--mode", choices=MODES, help=argparse.SUPPRESS)  # one round, in this process
    args = parser.parse_args()
    if args.mode:
        print(json.dumps(run_mode(args)))
        return
    runs: dict[str, list[dict]] = {mode: [] for mode in MODES}
    with tempfile.TemporaryDirectory() as home:
        for number in range(args.rounds):
            for mode in MODES if number % 2 == 0 else reversed(MODES):
                runs[mode].append(spawn(mode, home))
    result = {mode: summary(runs[mode]) for mode in MODES}
    settings = {name: value for name, value in vars(args).items() if name not in ("json", "mode")}
    machine = {"python": platform.python_version(), "cpus": os.cpu_count(), "load": os.getloadavg()[0]}
    print(f"Python {machine['python']}, {machine['cpus']} CPUs, load {machine['load']:.0f}; "
          + ", ".join(f"{name}={value}" for name, value in settings.items()))
    report(result)
    if args.json:
        args.json.write_text(json.dumps({"machine": machine, "settings": settings, **result}, indent=2) + "\n",
                             encoding="utf-8")


if __name__ == "__main__":
    main()
