"""Read-only launch graph and pure Family v1 projections.

Edges are recorded provenance. Activity text and a missing end timestamp never prove liveness.
"""
from __future__ import annotations

from collections import OrderedDict, defaultdict, deque
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sqlite3
import threading
import time

from hermes_family_storage import (
    POLICY_TARGET_INDEX,
    compression_owners,
    compression_tips,
    folder_project_id,
    read_folder_projects,
    read_metadata,
)
_DEFAULT_READ_METADATA = read_metadata
from session_rules.launches import waiting_count, waiting_phrase
from utils import mtime_is_racy


LIVE = frozenset({"working", "quiet", "needs_you"})
FINISHED = frozenset({"done", "failed", "stopped"})
STEPS = frozenset({"starting", "thinking", "writing", "tool", "waiting_helpers", "waiting_input",
                   "compressing", "retrying", "finalizing", "idle"})
TERMINAL = {"success": "done", "error": "failed", "failed_start": "failed",
            "user_stop": "stopped", "parent_stop": "stopped", "owner_restart": "paused_by_restart"}
# A thread's newest admission (``turn_last``: its outcome once terminal, else its status) -> status.
THREAD_TURN = {"completed": "done", "failed": "failed", "interrupted": "stopped", "cancelled": "stopped",
               "unknown": "paused_by_restart", "queued": "working", "started": "working"}
SESSION_FIELDS = ("id", "source", "user_id", "chat_id", "parent_session_id", "title", "started_at", "ended_at", "model",
                  "last_activity_at", "last_activity_description", "last_activity_kind", "last_activity_tool", "runtime_generation",
                  "end_reason", "model_config", "cwd")


@dataclass
class Profile:
    name: str
    sessions: dict[str, dict]
    launches: list[dict]
    aliases: dict[str, str] = field(default_factory=dict)
    owners: dict[str, str] = field(default_factory=dict)
    waits: dict[str, dict] = field(default_factory=dict)
    pruned_children: dict[tuple, set[tuple]] = field(default_factory=dict)


# Stably keyed by (name, resolved_path, seeds_key, walk, keep_sids_key) -> (state_sig, projects_sig, since, Profile, lease_entries)
# so a write to one profile's state.db replaces ONLY that profile's slot and never evicts other profiles.
_READ_PROFILE_CACHE: OrderedDict[tuple, tuple[tuple, tuple, float | None, Profile, tuple]] = OrderedDict()
_READ_PROFILE_CACHE_LOCK = threading.Lock()
_READ_PROFILE_CACHE_MAX = 256
# Stably keyed by (kind, scope_key, root, since) -> (versions_tuple, profiles_snapshot, failed_tuple, leases_by_profile)
_FAMILY_GRAPH_CACHE: OrderedDict[tuple, tuple[tuple, dict[str, Profile], tuple, dict[str, tuple]]] = OrderedDict()
_FAMILY_GRAPH_CACHE_MAX = 64


def _apply_live_leases(profile: Profile, lease_entries: tuple) -> Profile:
    """Re-evaluate cached turn leases against current wall-clock time and holder liveness (0 SQL)."""
    if not lease_entries:
        return profile
    from process_identity import holder_process_is_dead
    now = time.time()
    still_leased = {
        sid for sid, holder, exp in lease_entries
        if exp > now and not holder_process_is_dead(holder)
    }
    for sid, row in profile.sessions.items():
        if "turn_leased" in row:
            row["turn_leased"] = sid in still_leased
    return profile


def _attached_leases(profile: Profile) -> tuple | None:
    return getattr(profile, "_cached_lease_entries", None)


def _attach_leases(profile: Profile, lease_entries: tuple) -> Profile:
    # Private attribute (not a dataclass field, so dataclasses.asdict() is unaffected).
    object.__setattr__(profile, "_cached_lease_entries", lease_entries)
    return profile


def _drop_superseded(cache: OrderedDict, superseded: Callable[[tuple, tuple], bool]) -> None:
    """Drop the entries read from another state of a store that has moved on; the caller holds the lock.

    Seeds and cutoffs move with the graph, so most keys are asked for once. Without this their snapshots, thousands
    of rows each, stay until the size bound: well over a hundred megabytes that every full garbage collection walks."""
    for key in [key for key, entry in cache.items() if superseded(key, entry)]:
        del cache[key]


def _wal_change_token(db_path: Path) -> tuple | None:
    """Lock-safe WAL commit token via SQLite's ``PRAGMA data_version`` (never raw-opens ``-shm``)."""
    from hermes_cli.sqlite_safe_read import sqlite_data_version_token
    return sqlite_data_version_token(db_path)


def _db_files_signature(db_path: Path, *, allow_wal_probe: bool = True) -> tuple | None:
    """State stores have a tracked commit probe. Project folders use settled file signatures."""
    if allow_wal_probe:
        token = _wal_change_token(db_path)
        if token is not None:
            return (token, None)
        return None if db_path.exists() else (None, None)
    parts: list = []
    for is_wal, candidate in ((False, db_path), (True, Path(f"{db_path}-wal"))):
        try:
            st = candidate.stat()
        except FileNotFoundError:
            parts.append(None)
            continue
        except OSError:
            return None
        # Ignore empty -wal files created by read-only opens.
        if is_wal and st.st_size == 0:
            parts.append(None)
            continue
        if mtime_is_racy(st.st_mtime_ns):
            return None
        parts.append((st.st_mtime_ns, st.st_size, st.st_ino))
    return tuple(parts)


def _clone_profile(profile: Profile) -> Profile:
    return Profile(
        profile.name,
        {k: dict(v) for k, v in profile.sessions.items()},
        [dict(item) for item in profile.launches],
        dict(profile.aliases),
        dict(profile.owners),
        {k: dict(v) for k, v in profile.waits.items()},
        {k: set(v) for k, v in profile.pruned_children.items()},
    )


def invalidate_profile_cache() -> None:
    from hermes_cli.sqlite_safe_read import close_data_version_probes
    from hermes_family_storage import _cross_profile_edges_at_revision, _probe_at_revision
    with _READ_PROFILE_CACHE_LOCK:
        _READ_PROFILE_CACHE.clear()
        _FAMILY_GRAPH_CACHE.clear()
    _probe_at_revision.cache_clear()
    _cross_profile_edges_at_revision.cache_clear()
    close_data_version_probes()


def cached_family_graph(
    stable_key: tuple,
    versions: tuple,
    *,
    cacheable: bool,
    build,
) -> tuple[dict[str, Profile], list]:
    """Per-graph isolated snapshot cache shared by ``family.overview`` and ``session.family``.

    Validates *versions* inside the entry instead of embedding volatile DB signatures into the key,
    returns isolated cloned ``Profile`` objects (never double ``copy.deepcopy``), and never uses ``id()``.
    Active turn leases are cached with their ``(sid, holder, expires_at)`` metadata and re-checked
    against wall-clock expiry and process liveness on every hit (a new/renewed lease bumps
    ``data_version`` and misses automatically).
    """
    if cacheable:
        with _READ_PROFILE_CACHE_LOCK:
            hit = _FAMILY_GRAPH_CACHE.get(stable_key)
            if hit is not None and hit[0] == versions:
                _FAMILY_GRAPH_CACHE.move_to_end(stable_key)
                leases_map = hit[3]
                return (
                    {name: _apply_live_leases(_clone_profile(prof), leases_map.get(name, ())) for name, prof in hit[1].items()},
                    list(hit[2]),
                )
    profiles, failed = build()
    leases_by_profile: dict[str, tuple] = {}
    untracked_lease = False
    for name, prof in profiles.items():
        attached = _attached_leases(prof)
        if attached is not None:
            if attached:
                leases_by_profile[name] = attached
        elif any(session.get("turn_leased") for session in prof.sessions.values()):
            # Manually constructed Profile with turn_leased=True but no expiry/holder metadata: never cache.
            untracked_lease = True
            break
    if cacheable and not failed and not untracked_lease:
        snapshot = {name: _clone_profile(prof) for name, prof in profiles.items()}
        with _READ_PROFILE_CACHE_LOCK:
            # The same home reads the same stores. Versions have no order: a slow reader may drop a newer graph, which
            # costs one more read of it.
            _drop_superseded(_FAMILY_GRAPH_CACHE, lambda key, entry: key[1] == stable_key[1] and entry[0] != versions)
            _FAMILY_GRAPH_CACHE[stable_key] = (versions, snapshot, tuple(failed), leases_by_profile)
            _FAMILY_GRAPH_CACHE.move_to_end(stable_key)
            while len(_FAMILY_GRAPH_CACHE) > _FAMILY_GRAPH_CACHE_MAX:
                _FAMILY_GRAPH_CACHE.popitem(last=False)
    return profiles, failed


def _covers_cut(previous, since, snapshot):
    # A moving cutoff can only remove launches or report hints. Both SQL
    # predicates include equality. Never infer rows for an earlier window.
    if previous == since:
        return True
    if previous is None or since is None or since < previous:
        return False
    for launch in snapshot.launches:
        end = launch.get("finished_at")
        if end is not None and (not isinstance(end, (float, int)) or previous <= end < since):
            return False
    return True


def read_profile(
    name: str,
    path: Path,
    *,
    trace=None,
    seeds=None,
    since=None,
    walk="descendants",
    keep_sids=(),
    policies=True,
) -> Profile:
    """One read-only metadata cut, optionally restricted to an indexed launch graph.

    ``policies=False`` leaves ``aliases`` and ``owners`` empty for a caller that checks neither: they come from each
    chat's stored policy, a document of about a hundred kilobytes."""
    resolved = Path(path).resolve()
    projects_path = resolved.parent / "projects.db"
    cache_key = None
    state_sig = None
    projects_sig = None
    keep_sids_key = None if keep_sids is None else (tuple(keep_sids) if keep_sids else ())
    if trace is None:
        state_sig = _db_files_signature(resolved)
        projects_sig = _db_files_signature(projects_path, allow_wal_probe=False)
        if state_sig is not None and state_sig[0] is not None and projects_sig is not None:
            seeds_key = None if seeds is None else tuple(tuple(s) for s in seeds)
            if keep_sids_key == ():
                cache_key = (name, str(resolved), seeds_key, walk)
            else:
                cache_key = (name, str(resolved), seeds_key, walk, keep_sids_key)
            if not policies:
                cache_key += ("no_policies",)
            with _READ_PROFILE_CACHE_LOCK:
                cached = _READ_PROFILE_CACHE.get(cache_key)
                if (
                    cached is not None
                    and cached[0] == state_sig
                    and cached[1] == projects_sig
                    and _covers_cut(cached[2], since, cached[3])
                ):
                    _READ_PROFILE_CACHE.move_to_end(cache_key)
                    cloned = _apply_live_leases(_clone_profile(cached[3]), cached[4])
                    return _attach_leases(cloned, cached[4])
    from hermes_cli.sqlite_safe_read import connect_tracked
    uri = resolved.as_uri() + "?mode=ro"
    with closing(connect_tracked(uri, tracking_path=resolved, uri=True, timeout=2)) as conn:
        conn.row_factory = sqlite3.Row
        if trace is not None:
            conn.set_trace_callback(trace)
        conn.execute("PRAGMA query_only=1")
        conn.execute("BEGIN")
        # The policy index rides along so read_metadata can name it without a query of its own.
        schema = dict(conn.execute(
            f"SELECT name, sql FROM sqlite_master WHERE type='table' OR name='{POLICY_TARGET_INDEX}'").fetchall())
        tables = set(schema)
        columns = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
        fields = ",".join(f's."{field}"' if field in columns else f'NULL AS "{field}"' for field in SESSION_FIELDS)
        # The ledgers' columns from their stored CREATE text (SQLite rewrites it on ADD COLUMN), not a
        # PRAGMA: the read stays query-bound. A partial ledger simply has no thread status, or no waits.
        ledger, launch_ledger = (frozenset(re.findall(r"\w+", schema.get(table) or ""))
                                 for table in ("session_admissions", "work_launches"))
        meta_kwargs = dict(
            seeds=seeds, since=since, walk=walk,
            admission_columns=ledger, launch_columns=launch_ledger,
        )
        if keep_sids_key != ():
            meta_kwargs["keep_sids"] = keep_sids_key
        if not policies:
            meta_kwargs["policies"] = False
        # Support tests that monkeypatch read_metadata with a 5-tuple return value.
        if read_metadata is _DEFAULT_READ_METADATA:
            sessions, launches, aliases, owners, waits, lease_entries, pruned_children = read_metadata(
                conn, name, tables, columns, fields, return_leases=True, return_pruned=True, **meta_kwargs)
            leases_tracked = True
        else:
            sessions, launches, aliases, owners, waits = read_metadata(
                conn, name, tables, columns, fields, **meta_kwargs)
            lease_entries = ()
            pruned_children = {}
            leases_tracked = not any(r.get("turn_leased") for r in sessions.values())
        conn.rollback()
    folders = [] if projects_sig == (None, None) else read_folder_projects(projects_path)
    for session in sessions.values():
        session["projectId"] = folder_project_id(session.get("cwd"), folders or ())
    result = Profile(name, sessions, launches, aliases, owners, waits, pruned_children)
    if leases_tracked:
        _attach_leases(result, lease_entries)
    if cache_key is not None and state_sig is not None and projects_sig is not None and folders is not None and leases_tracked:
        snapshot = _clone_profile(result)
        with _READ_PROFILE_CACHE_LOCK:
            # A commit token is (file, probe generation, data version), and the last two only grow for one path.
            _drop_superseded(_READ_PROFILE_CACHE, lambda key, entry: (
                key[:2] == cache_key[:2] and entry[0][0][1:] < state_sig[0][1:]))
            _READ_PROFILE_CACHE[cache_key] = (state_sig, projects_sig, since, snapshot, lease_entries)
            _READ_PROFILE_CACHE.move_to_end(cache_key)
            while len(_READ_PROFILE_CACHE) > _READ_PROFILE_CACHE_MAX:
                _READ_PROFILE_CACHE.popitem(last=False)
    return result


def terminal_cause_for(row: dict, live: dict):
    cause = row.get("terminal_cause")
    if cause not in TERMINAL or cause == "owner_restart":
        cause = live.get("terminal_cause") or cause
    # Older orphan reaps (ws_orphan_reap / startup_orphan_reap) stamped thread launches with
    # 'unknown' or 'owner_restart'; a thread is owner-hosted and governed by its newest turn.
    if is_thread(row) and cause in {"unknown", "owner_restart"} and row.get("turn_last") in THREAD_TURN:
        return None
    return cause


def activity_at(row: dict, live: dict):
    return max((value for value in (row.get("last_activity_at"), live.get("last_activity_at"))
                if value is not None), default=None)


def is_thread(row: dict) -> bool:
    return str(row.get("launch_id") or "").startswith("thread:")


def status_for(row: dict, live: dict, now: float) -> str:
    cause = terminal_cause_for(row, live)
    if cause in TERMINAL and cause != "owner_restart":
        return TERMINAL[cause]
    if live.get("pending_kind") in {"approval", "clarify"}:
        return "needs_you"
    if live.get("running") is True or (not live and cause not in TERMINAL and row.get("turn_leased")):
        threshold = 1200 if row["kind"] in {"lane", "teammate"} else 600
        activity = activity_at(row, live)
        return "quiet" if activity is not None and now - activity >= threshold else "working"
    if cause is None and is_thread(row) and row.get("turn_last") in THREAD_TURN:
        # A thread (a chat the thread tool opened) is hosted by the owner and never exits: its newest turn says.
        return THREAD_TURN[row["turn_last"]]
    return "paused_by_restart" if cause == "owner_restart" else "unknown"


def retained(node, since):
    return (node["status"] in LIVE | {"paused_by_restart"}
            or node["ended_at"] is None or node["ended_at"] >= since)


def node_id(profile: str, key: str, *, launch=False) -> str:
    return json.dumps([profile, "launch" if launch else "session", key], separators=(",", ":"), ensure_ascii=False)


class Family:
    def __init__(self, profiles: dict[str, Profile], *, live=None, now=None, unavailable_profiles=()):
        self.profiles = profiles
        self.live = live or {}
        self.now = time.time() if now is None else now
        referenced = {row[key] for snapshot in profiles.values() for row in snapshot.launches
                      for key in ("launcher_profile", "child_profile") if row[key] not in profiles}
        self.unavailable_profiles = sorted(set(unavailable_profiles) | referenced)
        self.rows = {}
        self.by_session = {}
        self.by_launch = {}
        self.children = defaultdict(list)
        self.pruned_children = defaultdict(set)
        self.waits = defaultdict(list)
        self.awaited_by = {}
        self.root_chats = {}
        self.tips = {p: compression_tips(s.sessions) for p, s in profiles.items()}
        self.owners = {p: compression_owners(s.sessions) for p, s in profiles.items()}
        self.live = dict(self.live)
        for (profile, sid), signal in list(self.live.items()):
            tip = self.tips.get(profile, {}).get(sid, sid)
            merged = {**self.live.get((profile, tip), {}), **signal}
            if signal.get("running") is True or self.live.get((profile, tip), {}).get("running") is True:
                merged["running"] = True
            self.live[(profile, tip)] = merged
        self._index()
        self._index_waits()

    def _index(self):
        for profile, snapshot in self.profiles.items():
            for launch in sorted(snapshot.launches, key=lambda row: (
                    row.get("finished_at") is None, row.get("created_at") or 0, row["launch_id"])):
                # The child's store is authoritative. A deleted bound session stays deleted.
                sid = launch["child_session_id"]
                if launch["child_profile"] != profile or (sid and sid not in snapshot.sessions):
                    continue
                original = sid
                sid = self.tips[profile].get(sid, sid)
                key = node_id(profile, sid or launch["launch_id"], launch=not sid)
                row = {**snapshot.sessions.get(sid, {}), **launch, "profile": profile, "session_id": sid}
                if original:
                    self.by_session[(profile, original)] = key
                self.rows[key] = row
                self.by_launch[(profile, launch["launch_id"])] = key
                if sid:
                    self.by_session[(profile, sid)] = key
        for profile, snapshot in self.profiles.items():
            for sid, session in snapshot.sessions.items():
                key = self.by_session.setdefault((profile, sid), node_id(profile, sid))
                if key not in self.rows:
                    self.rows[key] = {**session, "profile": profile, "session_id": sid, "kind": "chat"}
        for profile, tips in self.tips.items():
            for sid, tip in tips.items():
                self.by_session[(profile, sid)] = self.by_session[(profile, tip)]
        for key, row in self.rows.items():
            profile = row["profile"]
            parent = None
            if row.get("launch_id"):
                if row.get("parent_launch_id"):
                    parent = self.by_launch.get((profile, row["parent_launch_id"]))
                if parent is None:
                    parent = self.by_session.get((row["launcher_profile"], row["launcher_session_id"]))
            row["parent"] = parent
            if parent and parent != key:
                self.children[parent].append(key)
        self._index_pruned_children()

    def _index_pruned_children(self):
        for profile, snapshot in self.profiles.items():
            for parent_ref, child_keys in (snapshot.pruned_children or {}).items():
                parent = self._resolve_pruned_parent(profile, parent_ref)
                if not parent:
                    continue
                for ck in child_keys:
                    if ck[0] == "s" and (profile, ck[1]) in self.by_session:
                        continue
                    if ck[0] == "l" and (profile, ck[1]) in self.by_launch:
                        continue
                    self.pruned_children[parent].add((profile, ck))

    def _resolve_pruned_parent(self, profile, parent_ref):
        kind = parent_ref[0]
        if kind == "l":
            return self.by_launch.get((profile, parent_ref[1]))
        if kind == "s":
            return self.by_session.get((profile, parent_ref[1]))
        if kind == "x":
            return self.by_session.get((parent_ref[1], parent_ref[2]))
        return None

    def _index_waits(self):
        """Open waits by the waiting thread's node, and that node by the node of each process it is owed. The brief keeps
        the session it was sent to; ``by_session`` leads from there to the node of a compressed chat."""
        for profile, snapshot in self.profiles.items():
            for launch_id, wait in snapshot.waits.items():
                thread = self.by_session.get((profile, wait["session_id"]))
                if thread is None:
                    continue
                self.waits[thread].append(wait)
                if process := self.by_launch.get((profile, launch_id)):
                    self.awaited_by[process] = thread

    def _root_chat(self, key):
        path = set()
        while key not in self.root_chats and key not in path:
            path.add(key)
            row = self.rows[key]
            if not row.get("parent"):
                root = ((row["launcher_profile"], row["launcher_session_id"]) if row.get("launch_id")
                        else (row["profile"], row["session_id"]))
                if root[0] not in self.profiles or root[1] not in self.profiles[root[0]].sessions:
                    root = (None, None)
                break
            key = row["parent"]
        else:
            root = self.root_chats.get(key, (None, None))
        self.root_chats.update((node, root) for node in path)
        return root

    def _signal(self, profile, sid):
        tip = self.tips.get(profile, {}).get(sid, sid)
        return self.live.get((profile, tip), {})

    def _progress(self, key, live):
        """A node's status, step and activity text. A thread between turns that is still owed a background result is at
        work, said with the status and step every shipped app already knows."""
        row, waits = self.rows[key], self.waits.get(key)
        status = status_for(row, live, self.now)
        if waits:
            # Opened as the root, a thread has no launch row, and once compressed its turns stay with the session the
            # brief was sent to. There its newest turn says whether it is between turns.
            briefed = self.profiles[row["profile"]].sessions.get(waits[0]["session_id"], {})
            over = status if status != "unknown" else THREAD_TURN.get(briefed.get("turn_last"))
            if over in FINISHED:
                phrase = waiting_phrase(waits)
                return "working", "waiting_helpers", phrase[0].upper() + phrase[1:]
        step = row.get("last_activity_kind") or live.get("step_kind")
        return status, step if status in LIVE and step in STEPS else None, row.get("last_activity_description")

    def _node(self, key, *, root=False, root_ref=None):
        row = self.rows[key]
        profile, sid = row["profile"], row["session_id"]
        live = self._signal(profile, sid) if sid else self.live.get((profile, row.get("backend_ref") or row.get("launch_id")), {})
        cause = terminal_cause_for(row, live)
        status, step, activity = self._progress(key, live)
        waits = self.waits.get(key, [])
        pending = live.get("pending_kind") if status == "needs_you" else None
        session = self.profiles[profile].sessions.get(sid, {})
        kind = "chat" if root else row["kind"]
        root_profile, root_session_id = (profile, sid) if root else root_ref or self._root_chat(key)
        backend_ref = (row.get("backend_ref") or live.get("backend_ref")) if kind in {"helper", "process", "check_in"} else None
        actions = ["open"] if sid or row.get("launch_id") else []
        needs = {"kind": pending, "session_id": live.get("control_session_id", sid), "profile": profile} if pending and sid else None
        if needs and live.get("can_answer"):
            actions.append("answer")
        # A paused thread's queue waits on its cut-off turn, which resume doesn't clear: open it instead.
        if status == "paused_by_restart" and kind in {"lane", "helper", "teammate"} and not is_thread(row):
            actions.append("resume")
        if status in LIVE and kind in {"helper", "process"} and live.get("can_stop"):
            actions.append("stop")
        if waits or is_thread(row) and cause is None:
            ended_at = ((activity_at(row, live) or row.get("finished_at") or row.get("created_at"))
                        if status in FINISHED else None)
        else:
            ended_at = next((value for value in (row.get("finished_at"), live.get("ended_at"),
                                                 None if row.get("launch_id") else row.get("ended_at"))
                             if value is not None), None)
        return {"node_id": key, "parent_node_id": None if root else row.get("parent"), "kind": kind,
                "profile": profile, "session_id": sid, "title": row.get("title") if row.get("launch_id") else None,
                "full_title": session.get("title"), "projectId": session.get("projectId"), "workspace": session.get("cwd"),
                "batch_id": row.get("batch_id"), "status": status,
                "step_kind": step, "step_tool": (row.get("last_activity_tool") or live.get("step_tool")) if step == "tool" else None,
                "activity_text": activity,
                "waiting_on": [{"kind": "process", "node_id": self.by_launch.get((profile, wait["launch_id"])),
                                "profile": profile, "title": wait["title"], "started_at": wait["awaited_at"],
                                "detail": None} for wait in waits],
                "started_at": row.get("created_at", row.get("started_at")),
                "ended_at": ended_at,
                "last_activity_at": activity_at(row, live),
                "model": row.get("model"), "terminal_cause": cause,
                "needs_you": needs, "next_run_at": row.get("next_run_at") if kind == "check_in" else None,
                "exit_code": live.get("exit_code") if kind == "process" else None,
                "command": live.get("command") if kind == "process" else None,
                "report_hint": ((row.get("report_hint") or live.get("report_hint"))
                                if (kind == "lane" or is_thread(row)) and status in FINISHED else None),
                "child_count": len(self.children[key]) + len(self.pruned_children.get(key, ())), "backend_ref": backend_ref,
                "root_profile": root_profile, "root_session_id": root_session_id, "actions": actions}

    def _walk(self, root):
        root_ref = (self.rows[root]["profile"], self.rows[root]["session_id"])
        queue, seen, out = deque([(root, 0)]), {root}, []
        truncated = False
        while queue:
            parent, depth = queue.popleft()
            if depth >= 64:
                truncated |= bool(self.children[parent])
                continue
            for key in self.children[parent]:
                if key in seen:
                    continue
                seen.add(key)
                out.append(self._node(key, root_ref=root_ref))
                queue.append((key, depth + 1))
        return out, truncated

    def _add_live_children(self, nodes):
        """A node also waits on the live work under it, and says what that work waits on in turn."""
        shown = {node["node_id"]: node for node in nodes}
        for node in nodes:
            parent = shown.get(node["parent_node_id"])
            if parent is None or node["status"] not in LIVE or node["kind"] not in {"helper", "lane", "teammate", "background"}:
                continue
            waits = self.waits.get(node["node_id"]) if node["step_kind"] == "waiting_helpers" else None
            parent["waiting_on"].append({
                "kind": node["kind"], "node_id": node["node_id"], "profile": node["profile"],
                "title": node["title"] or node["full_title"], "started_at": node["started_at"],
                "detail": waiting_count(len(waits)) if waits else None})

    def _session_family_core(self, root, *, since, limit, include_batches=True):
        nodes, truncated = self._walk(root)
        nodes = sorted((n for n in nodes if retained(n, since)), key=lambda n: (n["started_at"] or 0, n["node_id"]))
        if limit is not None and len(nodes) > limit:
            removable = sorted(
                (n for n in nodes if n["ended_at"] is not None and n["status"] not in LIVE | {"paused_by_restart"}),
                key=lambda n: (n["ended_at"] or 0, n["started_at"] or 0, n["node_id"]),
            )
            drop = {n["node_id"] for n in removable[:len(nodes) - limit]}
            truncated = True
            nodes = [n for n in nodes if n["node_id"] not in drop]
        batches = {}
        if include_batches:
            for node in nodes:
                if batch := node["batch_id"]:
                    row = self.rows[node["node_id"]]
                    key = (node["profile"], batch, node["parent_node_id"])
                    entry = batches.setdefault(key, {"batch_id": batch, "batch_name": row.get("batch_name"),
                        "parent_node_id": node["parent_node_id"], "created_at": node["started_at"], "size": 0})
                    entry["size"] += 1
                    entry["created_at"] = min(entry["created_at"], node["started_at"])
        root_node = self._node(root, root=True)
        self._add_live_children([root_node, *nodes])
        return root_node, nodes, list(batches.values()), truncated

    def session_family(self, profile, session_id, *, since=None, limit=200):
        root = self.by_session[(profile, session_id)]
        since = self.now - 43200 if since is None else since
        limit = 200 if limit is None else limit
        root_node, nodes, batches, truncated = self._session_family_core(
            root, since=since, limit=limit, include_batches=True,
        )
        return {"protocol_version": 1, "root": root_node, "nodes": nodes,
                "batches": batches, "complete": not self.unavailable_profiles,
                "unavailable_profiles": self.unavailable_profiles, "truncated": truncated, "generated_at": self.now}

    def _helper_parent_idle(self, row):
        profile = row.get("launcher_profile", row["profile"])
        sid = row.get("launcher_session_id", row.get("parent_session_id"))
        signal = self._signal(profile, sid)
        if signal.get("running") is True or signal.get("pending_kind") in {"approval", "clarify"}:
            return False
        parent = self.by_session.get((profile, sid))
        if self.waits.get(parent):
            return False  # between turns, not done: the result it is owed starts another one
        if signal.get("running") is False:
            return True
        if parent and status_for(self.rows[parent], signal, self.now) in FINISHED | {"paused_by_restart"}:
            return True
        snapshot = self.profiles.get(profile)
        sid = self.owners.get(profile, {}).get(sid, sid)
        session = snapshot.sessions.get(sid, {}) if snapshot else {}
        return session.get("turn_terminal") == 1 and session.get("turn_unresolved") == 0

    def overview(self, *, since=None, coming_up_within=None):
        since = self.now - 43200 if since is None else since
        within = 7200 if coming_up_within is None else coming_up_within
        roots, earlier = [], []
        all_nodes = {}
        for key, row in self.rows.items():
            if (row.get("parent") or row["kind"] != "chat" or not self.children[key]
                    or self.by_session[(row["profile"], row["session_id"])] != key):
                continue
            root, nodes, _, _ = self._session_family_core(key, since=since, limit=None, include_batches=False)
            all_nodes.update((n["node_id"], n) for n in nodes)
            live = [n for n in nodes if n["status"] in LIVE]
            failed = sum(n["status"] == "failed" for n in nodes)
            if live:
                # A live thread stands for the processes it waits on, so it is the leaf, not they.
                shown = {n["node_id"] for n in live}
                leaves = [n for n in live if self.awaited_by.get(n["node_id"]) not in shown]
                live_parents = {n["parent_node_id"] for n in leaves}
                roots.append({"root": root, "live_leaves": [n for n in leaves if n["node_id"] not in live_parents],
                              "live_count": len(live), "total_count": len(nodes) + 1,
                              "needs_you_count": sum(n["status"] == "needs_you" for n in nodes), "failed_count": failed})
            elif nodes and all(n["status"] in FINISHED and n["ended_at"] is not None for n in nodes):
                ended = max(n["ended_at"] for n in nodes)
                if ended >= since:
                    earlier.append({"root": root, "total_count": len(nodes) + 1, "failed_count": failed, "ended_at": ended})
        for key, row in self.rows.items():
            if not row.get("launch_id") or key in all_nodes:
                continue
            node = self._node(key)
            if retained(node, since):
                all_nodes[key] = node
        needs = {key: node for key, node in all_nodes.items() if node["status"] == "needs_you"}
        coming = {key: node for key, node in all_nodes.items() if node["kind"] == "check_in"
                  and node["next_run_at"] is not None and self.now <= node["next_run_at"] <= self.now + within}
        team = []
        for profile in sorted(self.profiles):
            live = [n for n in all_nodes.values() if n["profile"] == profile and n["status"] in LIVE]
            team.append({"profile": profile, "state": "needs_you" if any(n["status"] == "needs_you" for n in live)
                         else "working" if live else "resting", "live_count": len(live)})
        roots.sort(key=lambda r: max((n["last_activity_at"] or n["started_at"] or 0 for n in r["live_leaves"]), default=0), reverse=True)
        earlier.sort(key=lambda r: r["ended_at"], reverse=True)
        failed = [node for key, node in all_nodes.items() if node["status"] == "failed"
                  and node["ended_at"] is not None and node["ended_at"] >= since
                  and (node["kind"] in {"lane", "teammate", "check_in_run", "process", "background"}
                       or node["kind"] == "helper" and self._helper_parent_idle(self.rows[key]))]
        failed.sort(key=lambda node: (node["ended_at"], node["node_id"]), reverse=True)
        return {"protocol_version": 1, "team": team, "needs_you": list(needs.values()), "roots": roots,
                "coming_up": sorted(coming.values(), key=lambda n: n["next_run_at"]), "earlier": earlier,
                "failed": failed,
                "complete": not self.unavailable_profiles, "unavailable_profiles": self.unavailable_profiles,
                "generated_at": self.now}
