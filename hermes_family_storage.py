"""Indexed, read-only selection of Family launch graphs."""
import json
import sqlite3
import time
from contextlib import closing
from functools import lru_cache
from pathlib import Path


POLICY_TARGET_INDEX = "idx_state_meta_local_target"


def read_folder_projects(path):
    """Profile-local folder ownership, read-only: polling must not create/migrate projects.db."""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
            conn.execute("PRAGMA query_only=1")
            return conn.execute(
                "SELECT pf.path, pf.project_id FROM project_folders pf "
                "JOIN projects p ON p.id=pf.project_id WHERE p.archived=0 "
                "ORDER BY length(pf.path) DESC").fetchall()
    except (OSError, sqlite3.Error):
        # Folder presentation is optional; an absent/old/unreadable store is not a missing family.
        return None


def folder_project_id(cwd, folders):
    """Match the phone's ordinary-session assignment: longest exact/ancestor folder wins."""
    if not cwd:
        return None
    return next((pid for path, pid in folders if cwd == path or cwd.startswith(
        path if path.endswith("/") else path + "/")), None)


def compression_edge(columns, child="child", parent="parent", *, lease=False):
    if "end_reason" not in columns:
        return "0"
    # The lease writer allows subagent continuations; Family display aliases do not.
    sources = "('tool')" if lease else "('subagent','tool')"
    clause = (f"{parent}.end_reason='compression' AND COALESCE({child}.source,'') NOT IN {sources}")
    if "model_config" in columns:
        for marker in ("_branched_from", "_delegate_from", "_reset_from"):
            clause += (f" AND COALESCE(CASE WHEN json_valid({child}.model_config) THEN "
                       f"json_extract({child}.model_config,'$.{marker}') END,'') != {parent}.id")
    return clause


def selection(name, columns, has_launches, seeds, since, walk):
    """Return a recursive selector shared by launch and session reads."""
    if seeds is None and since is None:
        return "", (), None
    if seeds is None and has_launches:
        initial = ("SELECT child_profile,child_session_id,launch_id FROM work_launches "
                   "WHERE finished_at IS NULL OR finished_at>=? OR terminal_cause='owner_restart'")
        params = (since,)
    else:
        initial = "SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]'),NULL FROM json_each(?)"
        params = (json.dumps(seeds or []),)
    edge = compression_edge(columns)
    sql = f"""WITH RECURSIVE reached(profile,sid,lid) AS (
        {initial}
        UNION
        SELECT ?,parent.id,NULL FROM reached r CROSS JOIN sessions child ON child.id=r.sid
        JOIN sessions parent ON parent.id=child.parent_session_id
        WHERE r.profile=? AND {edge}
        UNION
        SELECT ?,child.id,NULL FROM reached r CROSS JOIN sessions parent ON parent.id=r.sid
        JOIN sessions child ON child.parent_session_id=parent.id
        WHERE r.profile=? AND {edge}
    """
    params += (name, name, name, name)
    if has_launches and walk == "ancestors":
        sql += """ UNION
        SELECT w.launcher_profile,w.launcher_session_id,NULL FROM reached r
        CROSS JOIN work_launches w ON w.launch_id=r.lid WHERE r.profile=?
        UNION
        SELECT w.child_profile,w.child_session_id,w.launch_id FROM reached r
        CROSS JOIN work_launches w ON w.child_session_id=r.sid WHERE r.profile=?
        UNION
        SELECT w.child_profile,w.child_session_id,w.launch_id FROM reached r
        CROSS JOIN work_launches child ON child.launch_id=r.lid
        JOIN work_launches w ON w.launch_id=child.parent_launch_id WHERE r.profile=?
        """
        params += (name, name, name)
    elif has_launches:
        sql += """ UNION
        SELECT w.child_profile,w.child_session_id,w.launch_id FROM reached r
        CROSS JOIN work_launches w ON w.launcher_profile=r.profile AND w.launcher_session_id=r.sid
        UNION
        SELECT w.child_profile,w.child_session_id,w.launch_id FROM reached r
        CROSS JOIN work_launches w ON w.parent_launch_id=r.lid WHERE r.profile=?
        """
        params += (name,)
    return sql + ") ", params, "id IN (SELECT sid FROM reached WHERE profile=?)"


_REPORT_HINT_SURVIVING_CAP = 200
_CONCRETE_TERMINAL = frozenset({"success", "error", "failed_start", "user_stop", "parent_stop"})


def _prune_descendant_graph(conn, name, all_lids, all_sids, *, seeds, since, keep_sids=()):
    """Prune dead leaf launches (concrete terminal receipts older than *since*) while keeping
    every live/recent/restart/thread/cross-profile launch, all of their ancestors back to *seeds*,
    and every seed + compression-chain session."""
    topo = conn.execute(
        "SELECT launch_id, parent_launch_id, launcher_profile, launcher_session_id, "
        "child_profile, child_session_id, finished_at, terminal_cause "
        "FROM work_launches WHERE launch_id IN (SELECT value FROM json_each(?))",
        (json.dumps(all_lids),),
    ).fetchall()
    by_lid = {r["launch_id"]: r for r in topo}
    by_child_sid = {}
    all_child_sids = set()
    for r in topo:
        cid = r["child_session_id"]
        if cid:
            by_child_sid.setdefault(cid, []).append(r["launch_id"])
            if r["child_profile"] == name:
                all_child_sids.add(cid)
    extra_keep = set(keep_sids or ())
    keep_lids = set()
    stack = []
    for r in topo:
        fin = r["finished_at"]
        cause = r["terminal_cause"]
        lid = r["launch_id"]
        cid = r["child_session_id"]
        if (
            fin is None
            or not isinstance(fin, (int, float))
            or fin >= since
            or cause not in _CONCRETE_TERMINAL
            or str(lid or "").startswith("thread:")
            or r["child_profile"] != name
            or (cid and cid in extra_keep)
        ):
            stack.append(lid)
    while stack:
        lid = stack.pop()
        if lid in keep_lids:
            continue
        keep_lids.add(lid)
        r = by_lid.get(lid)
        if r is None:
            continue
        plid = r["parent_launch_id"]
        if plid and plid in by_lid and plid not in keep_lids:
            stack.append(plid)
        lsid = r["launcher_session_id"]
        if r["launcher_profile"] == name and lsid in by_child_sid:
            for parent_lid in by_child_sid[lsid]:
                if parent_lid not in keep_lids:
                    stack.append(parent_lid)
    # Keep seeds, their compression chains (any reached sid that wasn't only a pruned launch's child),
    # explicitly requested keep_sids, and endpoints of kept launches.
    seed_sids = {sid for prof, sid in (seeds or ()) if prof == name and sid}
    pruned_child_sids = {
        r["child_session_id"]
        for lid, r in by_lid.items()
        if lid not in keep_lids and r["child_profile"] == name and r["child_session_id"]
    }
    kept_sids_set = seed_sids | extra_keep | {s for s in all_sids if s not in pruned_child_sids}
    for lid in keep_lids:
        r = by_lid[lid]
        if r["child_profile"] == name and r["child_session_id"]:
            kept_sids_set.add(r["child_session_id"])
        if r["launcher_profile"] == name and r["launcher_session_id"]:
            kept_sids_set.add(r["launcher_session_id"])
    return [lid for lid in all_lids if lid in keep_lids], [sid for sid in all_sids if sid in kept_sids_set]


def _report_hint_eligible(row: dict, cutoff: float) -> bool:
    """True when *row* qualifies for a last-assistant-reply report_hint lookup."""
    if not row.get("child_session_id"):
        return False
    cause = row.get("terminal_cause")
    finished = row.get("finished_at")
    if (
        row.get("kind") == "lane"
        and cause in ("success", "error", "user_stop", "parent_stop")
        and isinstance(finished, (int, float))
        and finished >= cutoff
    ):
        return True
    return (
        (cause is None or cause in ("unknown", "owner_restart"))
        and str(row.get("launch_id") or "").startswith("thread:")
    )


def _populate_report_hints(conn, launches: list[dict], *, since: float | None) -> None:
    """Defer ``report_hint`` lookups to only bounded surviving eligible launches (<=200)."""
    cutoff = -1e300 if since is None else since
    eligible = [row for row in launches if _report_hint_eligible(row, cutoff)]
    if not eligible:
        return
    # Preserve newest surviving launches up to the 200-node bound (never scan dead history).
    if len(eligible) > _REPORT_HINT_SURVIVING_CAP:
        eligible.sort(
            key=lambda r: (
                r.get("finished_at") is None,
                float(r.get("finished_at") or r.get("created_at") or 0.0),
                str(r.get("launch_id") or ""),
            ),
            reverse=True,
        )
        eligible = eligible[:_REPORT_HINT_SURVIVING_CAP]
    unique_cids = list(dict.fromkeys(str(r["child_session_id"]) for r in eligible))
    hints_by_cid: dict[str, str | None] = {}
    for cid in unique_cids:
        found = conn.execute(
            "SELECT m.content FROM messages m WHERE m.session_id=? "
            "AND m.role='assistant' AND m.content IS NOT NULL AND m.content<>'' "
            "AND (m.tool_calls IS NULL OR m.tool_calls='[]') "
            "ORDER BY m.id DESC LIMIT 1",
            (cid,),
        ).fetchone()
        text = found[0] if found is not None else None
        hints_by_cid[cid] = text.splitlines()[0] if isinstance(text, str) and text else None
    for row in eligible:
        row["report_hint"] = hints_by_cid.get(str(row["child_session_id"]))


def read_waits(conn):
    """Open waits by launch id, each with the chat that waits (its brief's session). Never narrowed to the graph being
    read: a wait is found through its brief, whichever session of the thread started the process."""
    return {row["launch_id"]: dict(row) for row in conn.execute(
        "SELECT w.launch_id, w.backend_ref AS process_id, w.title, w.awaited_at, a.target_session_id AS session_id "
        "FROM work_launches w JOIN session_admissions a ON a.admission_id=w.root_admission_id "
        "WHERE w.awaited=1 ORDER BY w.awaited_at, w.launch_id")}


def read_metadata(conn, name, tables, columns, fields, *, seeds=None, since=None, walk="descendants",
                  admission_columns=frozenset(), launch_columns=frozenset(),
                  return_leases=False, keep_sids=()):
    has_launches = "work_launches" in tables and walk != "lineage"
    walk = "ancestors" if seeds is None and since is not None else walk
    cte, params, _where = selection(name, columns, has_launches, seeds, since, walk)
    selected_params = (*params, name) if cte else ()
    if cte:
        # Execute the recursive reachability CTE ONCE instead of twice (launches + sessions).
        reached_rows = conn.execute(
            cte + "SELECT DISTINCT sid, lid FROM reached WHERE profile=?",
            selected_params,
        ).fetchall()
        all_sids = list(dict.fromkeys(r[0] for r in reached_rows if r[0] is not None))
        all_lids = list(dict.fromkeys(r[1] for r in reached_rows if r[1] is not None))
        if has_launches and seeds is not None and since is not None and walk == "descendants" and all_lids:
            all_lids, all_sids = _prune_descendant_graph(
                conn, name, all_lids, all_sids, seeds=seeds, since=since, keep_sids=keep_sids,
            )
        launches = [
            {**dict(r), "report_hint": None}
            for r in conn.execute(
                "SELECT w.* FROM work_launches w WHERE w.launch_id IN (SELECT value FROM json_each(?))",
                (json.dumps(all_lids),),
            )
        ] if has_launches and all_lids else []
        session_where = "s.id IN (SELECT value FROM json_each(?))"
        session_params = (json.dumps(all_sids),)
        has_sessions_to_fetch = bool(all_sids)
    else:
        launches = [
            {**dict(r), "report_hint": None}
            for r in conn.execute("SELECT w.* FROM work_launches w")
        ] if has_launches else []
        session_where, session_params = "1", ()
        has_sessions_to_fetch = True
    if has_launches and "messages" in tables and launches:
        _populate_report_hints(conn, launches, since=since)
    # A thread is owner-hosted and never exits: its newest admission says what it is doing or last did.
    last = (",(SELECT CASE WHEN status='terminal' THEN outcome ELSE status END FROM session_admissions "
            "WHERE target_session_id=s.id ORDER BY seq DESC LIMIT 1) AS turn_last"
            if {"outcome", "seq"} <= admission_columns else ",NULL AS turn_last")
    turn = (",(SELECT MAX(status IN ('started','unknown')) FROM session_admissions WHERE target_session_id=s.id) AS turn_unresolved"
            ",(SELECT MAX(status='terminal') FROM session_admissions WHERE target_session_id=s.id) AS turn_terminal" + last
            if "session_admissions" in tables else ",NULL AS turn_unresolved,NULL AS turn_terminal,NULL AS turn_last")
    sessions = {r["id"]: dict(r) for r in conn.execute(
        f"SELECT {fields}{turn} FROM sessions s WHERE {session_where}", session_params
    )} if has_sessions_to_fetch else {}
    aliases, owners = {}, {}
    if "state_meta" in tables and sessions:
        prefix = "gateway.local_policy.v1:"
        # Two releases gave POLICY_TARGET_INDEX different expressions: the raw JSON target and its text
        # form. One predicate per form lets either definition answer with an equality search; the raw one keeps
        # JSON comparison semantics (a numeric target is not its text). The index is named because an analyzed
        # store otherwise range-scans every policy, and only if present: a store may not have been migrated.
        indexed = f"INDEXED BY {POLICY_TARGET_INDEX} " if POLICY_TARGET_INDEX in tables else ""
        rows = conn.execute(
            "SELECT substr(key,?1), json_extract(value,'$.entry.session_id'), "
            f"json_extract(value,'$.principal_id') FROM state_meta {indexed}"
            "WHERE key GLOB 'gateway.local_policy.v1:*' AND json_valid(value) AND "
            "json_extract(value,'$.entry.session_id') IN (SELECT value FROM json_each(?2)) AND "
            "CAST(CASE WHEN json_valid(value) THEN json_extract(value, '$.entry.session_id') END AS TEXT) "
            "IN (SELECT value FROM json_each(?2))",
            (len(prefix) + 1, json.dumps(list(sessions))),
        ).fetchall()
        rows.sort(key=lambda r: r[0])  # the last alias in key order names the owner
        for row in rows:
            aliases[row[0]] = row[1]
            owners[row[0]] = owners[row[1]] = row[2]
    lease_entries = ()
    if "session_turn_leases" in tables and sessions:
        lease_entries = read_turn_leases(conn, sessions, columns)
    waits = read_waits(conn) if {"awaited", "root_admission_id"} <= launch_columns and admission_columns else {}
    if return_leases:
        return sessions, launches, aliases, owners, waits, lease_entries
    return sessions, launches, aliases, owners, waits


def read_turn_leases(conn, sessions, columns):
    """One bounded lease read, inverted from active leases down compression lineages."""
    from process_identity import holder_process_is_dead
    now = time.time()
    active_rows = conn.execute(
        "SELECT conversation_id, holder, expires_at FROM session_turn_leases WHERE expires_at > ?",
        (now,),
    ).fetchall()
    live_by_root = {}
    for row in active_rows:
        holder = row["holder"]
        if not holder_process_is_dead(holder):
            live_by_root.setdefault(row["conversation_id"], []).append((holder, float(row["expires_at"])))
    if not live_by_root:
        for row in sessions.values():
            row["turn_leased"] = False
        return ()
    edge = compression_edge(columns, lease=True)
    # Start only from the active lease roots (typically 1-5 rows) instead of all sessions,
    # verifying each is a compression root and walking down compression continuations.
    descendants = conn.execute(f"""WITH RECURSIVE lineage(root_id, id) AS (
        SELECT s.id, s.id FROM sessions s
        WHERE s.id IN (SELECT value FROM json_each(?))
          AND NOT EXISTS (
            SELECT 1 FROM sessions child JOIN sessions parent ON parent.id=child.parent_session_id
            WHERE child.id=s.id AND {edge})
        UNION
        SELECT r.root_id, child.id FROM lineage r
        JOIN sessions parent ON parent.id=r.id
        JOIN sessions child ON child.parent_session_id=parent.id
        WHERE {edge}
    ) SELECT root_id, id FROM lineage""", (json.dumps(list(live_by_root)),)).fetchall()
    leased = set()
    entries = []
    for row in descendants:
        sid = row["id"]
        if sid in sessions:
            leased.add(sid)
            for holder, exp in live_by_root.get(row["root_id"], ()):
                entries.append((sid, holder, exp))
    for sid, row in sessions.items():
        row["turn_leased"] = sid in leased
    return tuple(entries)


def launch_probe(conn, seeds):
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='work_launches' AND type='table'").fetchone() is None:
        return False
    return conn.execute("SELECT 1 FROM json_each(?) r CROSS JOIN work_launches w "
                        "ON w.launcher_profile=json_extract(r.value,'$[0]') "
                        "AND w.launcher_session_id=json_extract(r.value,'$[1]') LIMIT 1",
                        (json.dumps(list(seeds)),)).fetchone() is not None


def _probe(path, seeds):
    from hermes_cli.sqlite_safe_read import connect_tracked
    with closing(connect_tracked(path.as_uri() + "?mode=ro", tracking_path=path, uri=True, timeout=2)) as conn:
        conn.execute("PRAGMA query_only=1")
        return launch_probe(conn, seeds)


@lru_cache(maxsize=256)
def _probe_at_revision(path, seeds, revision):
    return _probe(path, seeds)


def probe_path(path, seeds):
    """Avoid reopening every sibling to ask about the same recorded launch edges."""
    from hermes_cli.sqlite_safe_read import sqlite_data_version_token
    resolved = Path(path).resolve()
    if len(seeds) <= 64:
        revision = sqlite_data_version_token(resolved)
        if revision is not None:
            return _probe_at_revision(resolved, tuple(sorted(seeds)), revision)
    return _probe(resolved, seeds)


def merge_snapshot(snapshot, extra):
    snapshot.sessions.update(extra.sessions)
    launches = {r["launch_id"]: r for r in snapshot.launches}
    launches.update((r["launch_id"], r) for r in extra.launches)
    snapshot.launches = list(launches.values())
    snapshot.aliases.update(extra.aliases)
    snapshot.owners.update(extra.owners)
    snapshot.waits.update(extra.waits)


def overview_ancestors(paths, profiles, reader, since, filter_snapshot):
    seen = {(p, sid) for p, snapshot in profiles.items() for sid in snapshot.sessions}
    unavailable = []
    while True:
        refs = {(r["launcher_profile"], r["launcher_session_id"])
                for snapshot in profiles.values() for r in snapshot.launches} - seen
        refs = {(p, sid) for p, sid in refs if p in profiles}
        if not refs:
            return unavailable
        seen.update(refs)
        for profile, snapshot in profiles.items():
            seeds = sorted((p, sid) for p, sid in refs if p == profile)
            if not seeds:
                continue
            try:
                extra = reader(profile, paths[profile], seeds=seeds, since=since, walk="ancestors")
            except (OSError, sqlite3.Error):
                unavailable.append(profile)
                continue
            filter_snapshot(extra)
            merge_snapshot(snapshot, extra)
            seen.update((profile, sid) for sid in extra.sessions)


def _cross_profile_edges(path, own_profile):
    """Read only cross-profile launch edges from *path* (tiny subset of ``work_launches``)."""
    from hermes_cli.sqlite_safe_read import connect_tracked
    with closing(connect_tracked(path.as_uri() + "?mode=ro", tracking_path=path, uri=True, timeout=2)) as conn:
        conn.execute("PRAGMA query_only=1")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='work_launches' AND type='table'").fetchone() is None:
            return ()
        return tuple(
            (r[0], r[1], r[2], r[3], r[4])
            for r in conn.execute(
                "SELECT launcher_profile, launcher_session_id, finished_at, terminal_cause, launch_id "
                "FROM work_launches WHERE launcher_profile != ?",
                (own_profile,),
            ).fetchall()
        )


@lru_cache(maxsize=64)
def _cross_profile_edges_at_revision(path, own_profile, revision):
    return _cross_profile_edges(path, own_profile)


def _sibling_keep_sids(paths, target_profile, since):
    """Return ``target_profile`` session IDs referenced by any live/recent cross-profile launch in sibling stores."""
    if since is None or len(paths) <= 1:
        return ()
    from hermes_cli.sqlite_safe_read import sqlite_data_version_token
    keep = set()
    for profile, path in paths.items():
        if profile == target_profile:
            continue
        try:
            resolved = Path(path).resolve()
            revision = sqlite_data_version_token(resolved)
            edges = (
                _cross_profile_edges_at_revision(resolved, profile, revision)
                if revision is not None
                else _cross_profile_edges(resolved, profile)
            )
        except (OSError, sqlite3.Error):
            continue
        for lprof, lsid, fin, cause, lid in edges:
            if lprof != target_profile or not lsid:
                continue
            if (
                fin is None
                or not isinstance(fin, (int, float))
                or fin >= since
                or cause not in _CONCRETE_TERMINAL
                or str(lid or "").startswith("thread:")
            ):
                keep.add(lsid)
    return tuple(sorted(keep))


def read_graph(paths, reader, *, root=None, since=None, filter_snapshot=lambda snapshot: None, probe=None):
    from hermes_family import Profile
    import inspect
    probe = probe or (lambda profile, seeds: probe_path(paths[profile], seeds))
    accepts_keep_sids = False
    try:
        accepts_keep_sids = "keep_sids" in inspect.signature(reader).parameters
    except (TypeError, ValueError):
        accepts_keep_sids = False
    root_keep_sids = _sibling_keep_sids(paths, root[0], since) if root and accepts_keep_sids else ()
    profiles, unavailable = {}, []
    for profile, path in paths.items():
        try:
            if root and profile != root[0] and not probe(profile, [root]):
                profiles[profile] = Profile(profile, {}, [])
                continue
            extra_kw = {"keep_sids": root_keep_sids} if (root and profile == root[0] and root_keep_sids) else {}
            snapshot = reader(profile, path, seeds=[root] if root else None, since=since, **extra_kw)
        except (OSError, sqlite3.Error):
            unavailable.append(profile)
            continue
        filter_snapshot(snapshot)
        profiles[profile] = snapshot
    if not root:
        unavailable.extend(overview_ancestors(paths, profiles, reader, since, filter_snapshot))
    if root:
        reached = {root}
        for snapshot in profiles.values():
            reached.update((snapshot.name, sid) for sid in snapshot.sessions)
        queried = {p: {root} for p in paths}
        while True:
            pending = {p: reached - queried[p] for p in profiles if reached - queried[p]}
            if not pending:
                break
            for profile, seeds in pending.items():
                queried[profile].update(seeds)
                # A profile's local recursive closure already covers its own new ids.
                seeds = {seed for seed in seeds if seed[0] != profile}
                if not seeds:
                    continue
                try:
                    if not probe(profile, seeds):
                        continue
                    extra = reader(profile, paths[profile], seeds=sorted(seeds), since=since)
                except (OSError, sqlite3.Error):
                    unavailable.append(profile)
                    continue
                filter_snapshot(extra)
                merge_snapshot(profiles[profile], extra)
                reached.update((profile, sid) for sid in extra.sessions)
    return profiles, unavailable



def resolve_paths(edges):
    resolved = {}
    for start in edges:
        path, current = set(), start
        while current in edges and current not in resolved and current not in path:
            path.add(current)
            current = edges[current]
        target = resolved.get(current, current)
        resolved.update((key, target) for key in path)
        resolved.setdefault(current, target)
    return resolved


def compression_parent(row, sessions):
    parent = sessions.get(row.get("parent_session_id"))
    if not parent or parent.get("end_reason") != "compression" or row.get("source") in {"subagent", "tool"}:
        return None
    config = row.get("model_config")
    try:
        config = json.loads(config) if isinstance(config, str) and config else config
    except json.JSONDecodeError:
        config = None
    if isinstance(config, dict) and any(config.get(k) == parent["id"] for k in ("_branched_from", "_delegate_from", "_reset_from")):
        return None
    return parent["id"]


def compression_owners(sessions):
    """The logical claim owner stays at the root while compression advances the display tip."""
    return resolve_paths({sid: parent for sid, row in sessions.items()
                          if (parent := compression_parent(row, sessions))})


def compression_tips(sessions):
    """Normalize every compression alias to its preferred continuation, including stale siblings."""
    parents, children = {}, {}
    for sid, row in sessions.items():
        parent = compression_parent(row, sessions)
        if parent:
            parents[sid] = parent
            children.setdefault(parent, []).append(sid)
    def priority(sid):
        row = sessions[sid]
        return (2 if row.get("end_reason") == "compression" else 1 if row.get("ended_at") is None else 0,
                row.get("last_activity_at") or row.get("started_at") or 0, row.get("started_at") or 0, sid)
    roots = resolve_paths(parents)
    tips = resolve_paths({sid: max(ids, key=priority) for sid, ids in children.items()})
    return {sid: tips.get(roots.get(sid, sid), roots.get(sid, sid)) for sid in sessions}
