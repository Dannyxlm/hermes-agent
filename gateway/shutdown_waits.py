"""What a stopping gateway does before its adapters go: first the processes threads wait on, then its idle agents.

The order is the point. Closing an agent kills the processes it started and marks their output read, since nobody is
left to read it. A thread's brief is still owed that output, so its process is stopped here first, unread: the receipt
stays pending, and the next boot runs the follow-up turn that reports it.
"""
from __future__ import annotations

import asyncio
import logging

from terminal_backends import process_registry as processes

logger = logging.getLogger(__name__)

#: One kill's grace period, its tree check and its receipt. The final sweep retries what takes longer.
_STOP_S = 8.0
#: Left for the agents, the adapters and that sweep.
_RESERVE_S = 8.0


async def stop_awaited_processes(budget) -> None:
    """Stop, in every profile, the processes a thread waits on. Bounded; blocking kills run off the loop."""
    registry = processes.process_registry
    listed = await asyncio.to_thread(registry.list_sessions)
    waited_on = [p["session_id"] for p in listed if p.get("awaited") and p["status"] == "running"]
    if not waited_on:
        return
    kills = [asyncio.create_task(asyncio.to_thread(
        registry.kill_process, process_id, source="gateway_shutdown", consume_output=False))
        for process_id in waited_on]
    timeout = _STOP_S if budget is None else budget.bounded(_STOP_S, reserve_s=_RESERVE_S)
    done, late = await asyncio.wait(kills, timeout=timeout)
    logger.info("Shutdown: stopped %d process(es) threads were waiting on; %d still stopping", len(done), len(late))


async def close_idle_agents(runner) -> None:
    """Close the idle cached agents: their MemoryProviders may never have seen on_session_end()."""
    lock = getattr(runner, "_agent_cache_lock", None)
    cache = getattr(runner, "_agent_cache", None)
    if lock is None or cache is None:
        return
    with lock:
        idle = list(cache.items())
        cache.clear()
    for key, entry in idle:
        # Bounded + off-loop: a wedged memory provider here once made SIGTERM hang forever.
        await runner._cleanup_agent_resources_off_loop(
            entry[0] if isinstance(entry, tuple) else entry, context="shutdown idle-cache", session_key=key)
