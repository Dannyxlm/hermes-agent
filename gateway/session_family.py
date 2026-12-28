"""Native Family reads reuse profile grants without adopting or hydrating sessions."""
import asyncio
from collections import defaultdict
from functools import cache, partial
import logging
from pathlib import Path
import time

from gateway.session_authorities import require_serving, served_profile_name
from gateway.session_contract import SessionRef
from gateway.session_history_mount import LISTED_BINDINGS
from gateway.session_live_listing import LISTING_BATCH, _mounts
from gateway.session_persistence import authority_persistence
from gateway.session_retirement import LISTING_READ
from hermes_family import Family, read_profile
from hermes_family_runtime import resident_signals
from hermes_family_storage import (
    _CONCRETE_TERMINAL,
    compression_owners,
    compression_tips,
    launch_probe,
    probe_path,
    read_graph,
)
from hermes_cli.route_metrics import SLOW_PHONE_RPC_MS
from persistence.core.errors import AuthorityRefusal


def handlers(connection):
    return {"session.family": partial(read, connection), "family.overview": partial(read, connection, overview=True)}


def _connections(connection):
    from gateway.session_authorities import local_bots
    require_serving(connection.authority)
    if "session:read" not in connection.actor.capabilities or connection.actor.profile_id != connection.authority.profile_id:
        raise AuthorityRefusal("permission_denied")
    own = served_profile_name(connection.authority.profile_id)
    allowed, unavailable = {own: connection}, []
    from hermes_cli.profiles import list_profile_names
    known = set(list_profile_names())
    for bot in local_bots(connection.authority.runner):
        known.add(bot.name)
        if bot.name == own:
            continue
        try:
            sibling = connection._sibling_for(bot.name)
        except AuthorityRefusal:
            unavailable.append(bot.name)
            continue
        if sibling is None or bot.problem or bot.retiring:
            unavailable.append(bot.name)
        else:
            allowed[bot.name] = sibling
    unavailable.extend(known - set(allowed) - set(unavailable))
    return allowed, unavailable


def _pending(live, generation):
    from approval.gate import list_gateway_approvals
    for prompt_id, (route, prompt) in tuple(live.controls.pending.items()):
        if generation is None or prompt["execution_generation"] != generation:
            continue
        active = prompt_id in live.controls.remote_responders
        if prompt["kind"] == "clarify":
            active |= not route.event.is_set()
        else:
            active |= any(p["request_id"] == prompt_id for p in list_gateway_approvals(route))
        if active:
            return prompt["kind"]
    return None


def _stop_context(connection, target, live, registry):
    if "session:control" not in connection.actor.capabilities:
        return None
    authority = connection.authority
    store = getattr(authority.runner, "session_store", None)
    if store is None:
        return None
    with store._lock:
        entry = store._entries.get(live.route)
        if entry is None or entry.session_id != target:
            return None
    lookup = getattr(authority.runner, "_resident_agent_for", None)
    agent = lookup(live.route) if lookup else None
    if agent is None:
        return None
    owners = {target, agent.session_id}
    if registry is not None:
        with registry._active_subagents_lock:
            owners.update(r["subagent_id"] for r in registry._active_subagents.values()
                          if registry._is_descendant_of(r.get("agent"), agent))
    return agent, owners


def _signal_ids(profiles):
    """Include compressed aliases, unbound launches and parents outside an overview cut."""
    ids = {name: set(snapshot.sessions) | set(snapshot.aliases) for name, snapshot in profiles.items()}
    for name, snapshot in profiles.items():
        for row in snapshot.launches:
            if not row["child_session_id"]:
                ids[name].add(row.get("backend_ref") or row["launch_id"])
            if row["launcher_profile"] in ids:
                ids[row["launcher_profile"]].add(row["launcher_session_id"])
    return ids


async def _resident_sessions(connections, profiles, root, own):
    """Check bindings in bulk off-loop in bounded batches, then authorize current handles without yielding."""
    ids = _signal_ids(profiles)
    # Only unfinished helper or process launches can be stopped by a resident outside the selected lineage.
    controls = any(
        row["kind"] in {"process", "helper"} and row.get("terminal_cause") not in _CONCRETE_TERMINAL
        for p in profiles.values()
        for row in p.launches
    )
    residents = {}
    dropped = []
    for profile in list(profiles):
        connection = connections[profile]
        authority = connection.authority
        all_owners = (controls and "session:control" in connection.actor.capabilities
                      and getattr(getattr(authority, "runner", None), "_resident_agent_for", None) is not None)
        # Preserve authority order when several handles map to the same tip.
        candidates = [sid for sid in authority.sessions if all_owners or sid in ids[profile]]
        allowed = []
        profile_root = root if root and root[0] == profile else None
        try:
            for start in range(0, len(candidates), LISTING_BATCH):
                if start > 0:
                    await asyncio.sleep(0)
                chunk = candidates[start:start + LISTING_BATCH]
                bindings = {}
                skipped_mounts = set()
                while mounts := [sid for sid in _mounts(authority, chunk, bindings) if sid not in skipped_mounts]:
                    require_serving(authority)
                    try:
                        bindings.update(await asyncio.to_thread(authority_persistence(authority).bindings.history_bindings, mounts))
                    except AuthorityRefusal:
                        if profile != own:
                            raise
                        if profile_root and profile_root[1] in mounts:
                            raise
                        skipped_mounts.update(mounts)
                if skipped_mounts:
                    chunk = [sid for sid in chunk if sid not in skipped_mounts]
                token = LISTED_BINDINGS.set(bindings)
                listing = LISTING_READ.set(True)
                try:
                    allowed.extend(_authorized(connection, chunk, profile_root))
                finally:
                    LISTING_READ.reset(listing)
                    LISTED_BINDINGS.reset(token)
        except AuthorityRefusal:
            if profile == own:
                raise
            profiles.pop(profile, None)
            connections.pop(profile, None)
            dropped.append(profile)
            continue
        residents[profile] = allowed
    return residents, dropped


def _authorized(connection, candidates, root):
    allowed = []
    authority = connection.authority
    for sid in candidates:
        live = authority.sessions.get(sid)
        if live is None:
            # A mounted root vanished during the binding read. It must not
            # silently become an unchecked cold read, or trigger a restore.
            if root and sid == root[1]:
                raise AuthorityRefusal("not_found")
            continue
        try:
            authority.authorize(connection.actor, SessionRef(authority.profile_id, sid), "session:read")
        except AuthorityRefusal:
            if root and sid == root[1]:
                raise
            continue
        allowed.append((sid, live))
    return allowed


def _live_signals(connections, profiles, residents):
    import sys
    stop_parents, process_owners, session_signals = [], defaultdict(set), {}

    @cache
    def resolved(home):
        return str(Path(home).resolve())

    registry = sys.modules.get("agent.subagents.registry")
    for profile, connection in connections.items():
        if profile not in profiles:
            continue
        authority, snapshot = connection.authority, profiles[profile]
        tips = compression_tips(snapshot.sessions)
        owners = compression_owners(snapshot.sessions)
        for sid, live in residents[profile]:
            if authority.sessions.get(sid) is not live:
                continue
            target = snapshot.aliases.get(sid, sid)
            tip = tips.get(target, target)
            stored = snapshot.sessions.get(sid) or snapshot.sessions.get(owners.get(target, target), {})
            pending = _pending(live, stored.get("runtime_generation"))
            active_task = live.task is not None and not live.task.done()
            running = True if active_task else False if stored.get("turn_unresolved") == 0 and not pending else None
            session_signals[(profile, target)] = {"running": running, "pending_kind": pending, "control_session_id": sid,
                "can_answer": ("session:respond" if pending == "clarify" else "session:approve") in connection.actor.capabilities}
            session_signals[(profile, tip)] = dict(session_signals[(profile, target)])
            context = _stop_context(connection, target, live, registry)
            if context:
                parent, owner_ids = context
                stop_parents.append(parent)
                home = resolved(authority.profile_id)
                for key in (live.route, target):
                    process_owners[home, key].update(owner_ids)
    def can_stop_helper(agent):
        return registry is not None and any(registry._is_descendant_of(agent, parent) for parent in stop_parents)
    def can_stop_process(process):
        if not process_owners:
            return False
        owners = process_owners.get((resolved(process.owner_profile_home), process.session_key), ())
        return bool(owners) and (process.owner_task_id or process.task_id) in owners
    signals = resident_signals({p: c.authority.profile_id for p, c in connections.items() if p in profiles},
                              can_stop_helper=can_stop_helper, can_stop_process=can_stop_process)
    for key, signal in session_signals.items():
        resident = signals.setdefault(key, {})
        if signal["running"] is None:
            signal.pop("running")
        elif resident.get("running") is True:
            signal["running"] = True
        resident.update(signal)
    from hermes_family_systemd import systemd_signals
    signals.update(systemd_signals(profiles))
    return signals


def _filter_principal(snapshot, connection):
    profile = snapshot.name
    # Local sessions retain the same principal ownership rule as authority.authorize.
    if "session:operator" not in connection.actor.capabilities:
        denied = {sid for sid, owner in snapshot.owners.items() if owner != connection.actor.subject}
        denied.update(sid for sid, row in snapshot.sessions.items()
                      if (row.get("source") == "local" or str(row.get("chat_id") or "").startswith("local-"))
                      and row.get("user_id") != connection.actor.subject)
        snapshot.sessions = {sid: row for sid, row in snapshot.sessions.items() if sid not in denied}
        snapshot.launches = [r for r in snapshot.launches if r["child_session_id"] not in denied
                             and not (r["launcher_profile"] == profile and r["launcher_session_id"] in denied)]


def _read_profiles(connections, *, root=None, since=None):
    stores = {profile: authority_persistence(c.authority) for profile, c in connections.items()}
    holders = {profile: store._bound_store().holder() for profile, store in stores.items()}
    paths = {profile: holder.db_path for profile, holder in holders.items()}

    def probe(profile, seeds):
        db_path = paths[profile]
        if db_path and Path(db_path).exists():
            return probe_path(db_path, seeds)
        with holders[profile]._read_ctx() as conn:
            return launch_probe(conn, seeds)

    def reader(profile, path, *, seeds=None, since=None, walk="descendants", keep_sids=()):
        # Non-operator callers filter pruned sessions by principal ownership; disable descendant
        # pruning so pruned_children cannot include hidden children owned by another user.
        if "session:operator" not in connections[profile].actor.capabilities:
            keep_sids = None
        return read_profile(profile, path, seeds=seeds, since=since, walk=walk, keep_sids=keep_sids)

    return read_graph(paths, reader, root=root, since=since, probe=probe,
                      filter_snapshot=lambda snapshot: _filter_principal(snapshot, connections[snapshot.name]))


async def read(connection, ref, params, *, overview=False):
    from pydantic import ValidationError
    from tui_gateway.contracts.family import FamilySessionParams, FamilyOverviewParams
    try:
        params = (FamilyOverviewParams if overview else FamilySessionParams).model_validate(params, strict=True).model_dump()
    except ValidationError as exc:
        raise AuthorityRefusal("invalid_params") from exc
    started = time.perf_counter()
    since = params.get("since")
    if since is None:
        # Bucket default 12h storage cutoffs to 60s floors for both overview and session.family
        # so repeated polls hit _READ_PROFILE_CACHE while Family still filters at exact now - 43200.
        since = (int(time.time() - 43200) // 60) * 60

    def load():
        entered = time.perf_counter()
        connections, unavailable = _connections(connection)
        profile = served_profile_name(connection.authority.profile_id)
        root = None if overview else (profile, params["session_id"])
        connected = time.perf_counter()
        # read_profile owns revision, folder, cutoff and lease checks. A second
        # whole-graph cache can mask expiry, failures and project-only edits.
        profiles, failed = _read_profiles(connections, root=root, since=since)
        return connections, unavailable, profiles, failed, root, (entered, connected, time.perf_counter())

    connections, unavailable, profiles, failed, root, times = await asyncio.to_thread(load)
    entered, connected, loaded = times
    resumed = time.perf_counter()
    own = served_profile_name(connection.authority.profile_id)
    required = None
    if root:
        profile, sid = root
        if profile in failed:
            raise AuthorityRefusal("storage_unavailable")
        if profile not in profiles or sid not in profiles[profile].sessions:
            raise AuthorityRefusal("not_found")
        logical = next((key for key, target in profiles[profile].aliases.items() if target == sid), sid)
        required = profile, logical
    residents, dropped = await _resident_sessions(connections, profiles, required, own)
    if dropped:
        unavailable = list(unavailable) + dropped
    authorized = time.perf_counter()

    def project():
        projecting = time.perf_counter()
        signals = _live_signals(connections, profiles, residents)
        sampled = time.perf_counter()
        family = Family(profiles, live=signals, unavailable_profiles=unavailable + failed)
        if root is None:
            result = family.overview(since=params.get("since"), coming_up_within=params.get("coming_up_within"))
        else:
            result = family.session_family(*root, since=params.get("since"), limit=params.get("limit"))
        return result, projecting, sampled, time.perf_counter()

    result, projecting, sampled, finished = await asyncio.to_thread(project)
    require_serving(connection.authority)
    retired_siblings = []
    for profile, peer in list(connections.items()):
        if profile == own:
            continue
        try:
            require_serving(peer.authority)
        except AuthorityRefusal:
            retired_siblings.append(profile)
    if retired_siblings:
        for profile in retired_siblings:
            profiles.pop(profile, None)
            connections.pop(profile, None)
            residents.pop(profile, None)
        unavailable = list(unavailable) + retired_siblings
        result, projecting, sampled, finished = await asyncio.to_thread(project)
        require_serving(connection.authority)
    ended = time.perf_counter()
    if (ended - started) * 1000 >= SLOW_PHONE_RPC_MS:
        logging.getLogger(__name__).warning(
            "slow family read method=%s schedule_ms=%.1f grants_ms=%.1f graph_ms=%.1f residents_ms=%.1f "
            "signals_ms=%.1f projection_ms=%.1f",
            "family.overview" if overview else "session.family",
            1000 * (entered - started + resumed - loaded + projecting - authorized + ended - finished),
            1000 * (connected - entered), 1000 * (loaded - connected), 1000 * (authorized - resumed),
            1000 * (sampled - projecting), 1000 * (finished - sampled))
    return result
