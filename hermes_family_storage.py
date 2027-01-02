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


def _session_compression_roots(conn, columns, all_sids):
    """Return ``(existing_sids, comp_root)`` mapping every reached session to its compression root."""
    if not all_sids:
        return set(), {}
    existing_sids = set()
    comp_edges = {}
    if "end_reason" in columns:
        edge_sql = compression_edge(columns)
        for sid, pid in conn.execute(
            f"SELECT child.id, CASE WHEN parent.id IS NOT NULL AND {edge_sql} THEN parent.id ELSE NULL END "
            f"FROM sessions child LEFT JOIN sessions parent ON parent.id = child.parent_session_id "
            f"WHERE child.id IN (SELECT value FROM json_each(?))",
            (json.dumps(all_sids),),
        ):
            existing_sids.add(sid)
            if pid:
                comp_edges[sid] = pid
    else:
        existing_sids = {
            r[0]
            for r in conn.execute(
                "SELECT id FROM sessions WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(all_sids),),
            )
        }
    return existing_sids, resolve_paths(comp_edges)


def _index_winners(name, topo, existing_sids, root_of):
    """Replicate ``Family._index`` launch ordering to find the winning launch per node key."""
    indexed = {}
    valid_lids = set()
    for r in sorted(
        topo,
        key=lambda row: (row["finished_at"] is None, row["created_at"] or 0, row["launch_id"]),
    ):
        cid = r["child_session_id"]
        if r["child_profile"] != name or (cid and cid not in existing_sids):
            continue
        valid_lids.add(r["launch_id"])
        child_key = ("s", root_of(cid)) if cid else ("l", r["launch_id"])
        indexed[child_key] = r
    return indexed, valid_lids


def _collect_pruned_children(name, indexed, valid_lids, by_lid, keep_lids, kept_sids_roots, root_of):
    """Count pruned direct children per kept parent so ``child_count`` matches the unpruned graph."""
    if len(keep_lids) >= len(by_lid):
        return {}
    kept_keys = {("s", r_root) for r_root in kept_sids_roots} | {
        ("s", root_of(r["child_session_id"])) if r["child_session_id"] else ("l", lid)
        for lid in keep_lids
        if (r := by_lid.get(lid)) is not None and lid in valid_lids
    }
    pruned_children = {}
    for child_key, r in indexed.items():
        if child_key in kept_keys:
            continue
        plid = r["parent_launch_id"]
        if plid and plid in valid_lids:
            if plid not in keep_lids:
                continue
            parent_ref = ("l", plid)
        elif r["launcher_profile"] == name:
            lroot = root_of(r["launcher_session_id"])
            if lroot not in kept_sids_roots:
                continue
            parent_ref = ("s", lroot)
        else:
            parent_ref = ("x", r["launcher_profile"], r["launcher_session_id"])
        if parent_ref != child_key:
            pruned_children.setdefault(parent_ref, set()).add(child_key)
    return pruned_children


def _launch_is_kept_seed(r, name, since, extra_keep_roots, root_of):
    fin = r["finished_at"]
    cid = r["child_session_id"]
    return (
        fin is None
        or not isinstance(fin, (int, float))
        or fin >= since
        or r["terminal_cause"] not in _CONCRETE_TERMINAL
        or str(r["launch_id"] or "").startswith("thread:")
        or r["child_profile"] != name
        or bool(cid and root_of(cid) in extra_keep_roots)
    )


def _prune_descendant_graph(conn, name, columns, all_lids, all_sids, *, seeds, since, keep_sids=()):
    """Prune dead leaf launches (concrete terminal receipts older than *since*) while keeping
    every live/recent/restart/thread/cross-profile launch, all of their ancestors back to *seeds*
    (across compression chains and relaunches), every seed + compression-chain session, and exact
    pruned child identities per kept parent so ``child_count`` matches the unpruned graph."""
    topo = conn.execute(
        "SELECT launch_id, parent_launch_id, launcher_profile, launcher_session_id, "
        "child_profile, child_session_id, created_at, finished_at, terminal_cause "
        "FROM work_launches WHERE launch_id IN (SELECT value FROM json_each(?))",
        (json.dumps(all_lids),),
    ).fetchall()
    existing_sids, comp_root = _session_compression_roots(conn, columns, all_sids)
    def root_of(sid):
        return comp_root.get(sid, sid)
    by_lid = {r["launch_id"]: r for r in topo}
    indexed, valid_lids = _index_winners(name, topo, existing_sids, root_of)
    by_child_root = {}
    for r in topo:
        if r["child_session_id"] and r["child_profile"] == name:
            by_child_root.setdefault(root_of(r["child_session_id"]), []).append(r["launch_id"])
    extra_keep_roots = {root_of(s) for s in (keep_sids or ()) if s}
    # Decide liveness per winning node (not superseded relaunches) plus cross-profile edges.
    seed_rows = list(indexed.values()) + [r for r in topo if r["child_profile"] != name]
    stack = [r["launch_id"] for r in seed_rows if _launch_is_kept_seed(r, name, since, extra_keep_roots, root_of)]
    keep_lids = set()
    while stack:
        lid = stack.pop()
        if lid in keep_lids or (r := by_lid.get(lid)) is None:
            continue
        keep_lids.add(lid)
        if r["child_profile"] == name and r["child_session_id"]:
            stack.extend(s for s in by_child_root.get(root_of(r["child_session_id"]), ()) if s not in keep_lids)
        plid = r["parent_launch_id"]
        if plid and plid in by_lid and plid not in keep_lids:
            stack.append(plid)
        if r["launcher_profile"] == name and r["launcher_session_id"]:
            stack.extend(p for p in by_child_root.get(root_of(r["launcher_session_id"]), ()) if p not in keep_lids)
    kept_roots = {root_of(sid) for prof, sid in (seeds or ()) if prof == name and sid} | extra_keep_roots
    for lid in keep_lids:
        r = by_lid[lid]
        if r["child_profile"] == name and r["child_session_id"]:
            kept_roots.add(root_of(r["child_session_id"]))
        if r["launcher_profile"] == name and r["launcher_session_id"]:
            kept_roots.add(root_of(r["launcher_session_id"]))
    pruned_child_roots = {
        root_of(r["child_session_id"])
        for lid, r in by_lid.items()
        if lid not in keep_lids and r["child_profile"] == name and r["child_session_id"]
    }
    kept_sids = [sid for sid in all_sids if root_of(sid) in kept_roots or root_of(sid) not in pruned_child_roots]
    pruned_children = _collect_pruned_children(
        name, indexed, valid_lids, by_lid, keep_lids, {root_of(s) for s in kept_sids}, root_of,
    )
    return [lid for lid in all_lids if lid in keep_lids], kept_sids, pruned_children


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


def _failed_launches(launches, sessions):
    """The launches ``status_for`` can call failed: by their own receipt, or by the newest turn of a thread's tip."""
    tips = compression_tips(sessions)
    def turn(row):
        sid = row.get("child_session_id")
        return sessions.get(tips.get(sid, sid), {}).get("turn_last")
    return [row for row in launches if row.get("terminal_cause") in {"error", "failed_start"} or turn(row) == "failed"]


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
                  return_leases=False, keep_sids=(), return_pruned=False, policies=True):
    has_launches = "work_launches" in tables and walk != "lineage"
    walk = "ancestors" if seeds is None and since is not None else walk
    cte, params, _where = selection(name, columns, has_launches, seeds, since, walk)
    selected_params = (*params, name) if cte else ()
    pruned_children = {}
    if cte:
        # Execute the recursive reachability CTE ONCE instead of twice (launches + sessions).
        reached_rows = conn.execute(
            cte + "SELECT DISTINCT sid, lid FROM reached WHERE profile=?",
            selected_params,
        ).fetchall()
        all_sids = list(dict.fromkeys(r[0] for r in reached_rows if r[0] is not None))
        all_lids = list(dict.fromkeys(r[1] for r in reached_rows if r[1] is not None))
        if (
            has_launches
            and seeds is not None
            and since is not None
            and walk == "descendants"
            and all_lids
            and keep_sids is not None
        ):
            all_lids, all_sids, pruned_children = _prune_descendant_graph(
                conn, name, columns, all_lids, all_sids, seeds=seeds, since=since, keep_sids=keep_sids,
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
    if has_launches and "messages" in tables and launches:
        # The overview shows a report only on a failed node: reading every thread's last reply for it touched
        # hundreds of message pages and discarded them.
        shown = launches if walk != "ancestors" else _failed_launches(launches, sessions)
        _populate_report_hints(conn, shown, since=since)
    aliases, owners = {}, {}
    if policies and "state_meta" in tables and sessions:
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
    if return_leases and return_pruned:
        return sessions, launches, aliases, owners, waits, lease_entries, pruned_children
    if return_leases:
        return sessions, launches, aliases, owners, waits, lease_entries
    if return_pruned:
        return sessions, launches, aliases, owners, waits, pruned_children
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
    snap_leases = getattr(snapshot, "_cached_lease_entries", None)
    extra_leases = getattr(extra, "_cached_lease_entries", None)
    snap_had_untracked = snap_leases is None and any(s.get("turn_leased") for s in snapshot.sessions.values())
    extra_had_untracked = extra_leases is None and any(s.get("turn_leased") for s in extra.sessions.values())
    extra_session_ids = set(extra.sessions)

    snapshot.sessions.update(extra.sessions)
    launches = {r["launch_id"]: r for r in snapshot.launches}
    launches.update((r["launch_id"], r) for r in extra.launches)
    snapshot.launches = list(launches.values())
    snapshot.aliases.update(extra.aliases)
    snapshot.owners.update(extra.owners)
    snapshot.waits.update(extra.waits)
    extra_pruned = getattr(extra, "pruned_children", None)
    if extra_pruned:
        target_pruned = getattr(snapshot, "pruned_children", None)
        if target_pruned is None:
            target_pruned = {}
            snapshot.pruned_children = target_pruned
        for parent_ref, children in extra_pruned.items():
            target_pruned.setdefault(parent_ref, set()).update(children)

    # Combine tracked lease metadata across merged reads so cached_family_graph never
    # replays stale leases or clears valid leases arriving from merged snapshots.
    if snap_had_untracked or extra_had_untracked:
        if hasattr(snapshot, "_cached_lease_entries"):
            object.__delattr__(snapshot, "_cached_lease_entries")
    elif snap_leases is not None or extra_leases is not None:
        kept_snap = tuple(e for e in (snap_leases or ()) if e[0] not in extra_session_ids)
        merged_leases = tuple(dict.fromkeys((*kept_snap, *(extra_leases or ()))))
        object.__setattr__(snapshot, "_cached_lease_entries", merged_leases)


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
    """Read all cross-profile launcher references from *path* (tiny subset of ``work_launches``)."""
    from hermes_cli.sqlite_safe_read import connect_tracked
    with closing(connect_tracked(path.as_uri() + "?mode=ro", tracking_path=path, uri=True, timeout=2)) as conn:
        conn.execute("PRAGMA query_only=1")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='work_launches' AND type='table'").fetchone() is None:
            return ()
        return tuple(
            (r[0], r[1])
            # Two ranges, not ``!=``: SQLite answers an inequality by scanning the whole launcher index, and nearly
            # every launch is the profile's own.
            for r in conn.execute(
                "SELECT launcher_profile, launcher_session_id FROM work_launches "
                "WHERE launcher_profile < ?1 AND launcher_session_id IS NOT NULL UNION "
                "SELECT launcher_profile, launcher_session_id FROM work_launches "
                "WHERE launcher_profile > ?1 AND launcher_session_id IS NOT NULL",
                (own_profile,),
            ).fetchall()
        )


@lru_cache(maxsize=64)
def _cross_profile_edges_at_revision(path, own_profile, revision):
    return _cross_profile_edges(path, own_profile)


def _all_sibling_keep_sids(paths):
    """Return ``{profile: tuple(launcher_sids)}`` for every cross-profile launch across *paths*.

    Returns ``None`` if any sibling store fails to read so the caller disables descendant pruning
    rather than risking dropped descendants when that sibling succeeds moments later.
    """
    if len(paths) <= 1:
        return {}
    from hermes_cli.sqlite_safe_read import sqlite_data_version_token
    by_profile = {}
    for profile, path in paths.items():
        try:
            resolved = Path(path).resolve()
            revision = sqlite_data_version_token(resolved)
            edges = (
                _cross_profile_edges_at_revision(resolved, profile, revision)
                if revision is not None
                else _cross_profile_edges(resolved, profile)
            )
        except (OSError, sqlite3.Error):
            return None
        for lprof, lsid in edges:
            if lprof != profile and lprof in paths and lsid:
                by_profile.setdefault(lprof, set()).add(lsid)
    return {p: tuple(sorted(sids)) for p, sids in by_profile.items()}


def read_graph(paths, reader, *, root=None, since=None, filter_snapshot=lambda snapshot: None, probe=None):
    from hermes_family import Profile
    import inspect
    probe = probe or (lambda profile, seeds: probe_path(paths[profile], seeds))
    accepts_keep_sids = False
    try:
        accepts_keep_sids = "keep_sids" in inspect.signature(reader).parameters
    except (TypeError, ValueError):
        accepts_keep_sids = False
    can_keep = bool(root and since is not None and accepts_keep_sids)
    keep_by_profile = _all_sibling_keep_sids(paths) if can_keep else {}

    def keep_kw(profile):
        if not can_keep:
            return {}
        if keep_by_profile is None:
            # Sibling cross-profile scan failed: disable descendant pruning for this request.
            return {"keep_sids": None}
        sids = keep_by_profile.get(profile)
        return {"keep_sids": sids} if sids else {}

    profiles, unavailable = {}, []
    for profile, path in paths.items():
        try:
            if root and profile != root[0] and not probe(profile, [root]):
                profiles[profile] = Profile(profile, {}, [])
                continue
            snapshot = reader(profile, path, seeds=[root] if root else None, since=since, **keep_kw(profile))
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
                    extra = reader(profile, paths[profile], seeds=sorted(seeds), since=since, **keep_kw(profile))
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
