"""Read-only Hermex catalog snapshots and exact, revision-bound history pages."""
from __future__ import annotations

import base64
from collections import OrderedDict
from datetime import UTC, datetime
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from contextlib import contextmanager

from persistence.conversation.mobile import HistoryInterrupted
from persistence_assembly import mobile_reads

_CURSOR_KEY = secrets.token_bytes(32)
_CATALOGS = OrderedDict()
_CATALOG_LOCK = threading.Lock()
_DISCOVERY_STAMPS = OrderedDict()
_FILE_HASHES = OrderedDict()


class LiveConflict(ValueError):
    """The caller's snapshot no longer names the current state."""


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def cursor_encode(scope, position):
    data = json.dumps(position, sort_keys=True, separators=(",", ":")).encode()
    signature = hmac.digest(_CURSOR_KEY, digest(scope).encode() + data, "sha256")
    return base64.urlsafe_b64encode(signature + data).decode()


def cursor_decode(token, scope):
    try:
        raw = base64.b64decode(token, altchars=b"-_", validate=True)
        signature, data = raw[:32], raw[32:]
        if not hmac.compare_digest(signature, hmac.digest(_CURSOR_KEY, digest(scope).encode() + data, "sha256")):
            raise ValueError("signature")
        return json.loads(data)
    except (ValueError, TypeError, UnicodeError) as exc:
        raise LiveConflict("cursor expired or scope changed") from exc


def refresh_skill_commands(sc):
    from tools.skills_tool import skill_search_dirs, _get_disabled_skill_names
    from tools.skill_ledger import TRANSIENT_DIRS
    roots, _ = skill_search_dirs()
    records = []
    for _priority, root in roots:
        for directory, dirs, files in os.walk(root):
            dirs[:] = [name for name in dirs if name not in TRANSIENT_DIRS and not name.startswith(".")]
            for path in [Path(directory), *([Path(directory) / "SKILL.md"] if "SKILL.md" in files else [])]:
                stat = path.stat()
                records.append((str(path), stat.st_mtime_ns, stat.st_size))
    key = (sc._resolve_skill_commands_platform(), sc._resolve_skill_commands_home(), sc._resolve_skill_commands_project())
    stamp = digest([sorted(records), sorted(_get_disabled_skill_names())])
    with _CATALOG_LOCK:
        changed = _DISCOVERY_STAMPS.get(key) != stamp
    if changed:
        sc.scan_skill_commands()
        with _CATALOG_LOCK:
            _DISCOVERY_STAMPS[key] = stamp
            _DISCOVERY_STAMPS.move_to_end(key)
            while len(_DISCOVERY_STAMPS) > 128:
                _DISCOVERY_STAMPS.popitem(last=False)


def _file_hash(path, stat):
    key = (str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    with _CATALOG_LOCK:
        cached = _FILE_HASHES.get(key)
    if cached is not None:
        return cached
    value = hashlib.sha256(path.read_bytes()).hexdigest()
    with _CATALOG_LOCK:
        _FILE_HASHES[key] = value
        while len(_FILE_HASHES) > 16384:
            _FILE_HASHES.popitem(last=False)
    return value


def owned_lineage(db, session_id, profile):
    with mobile_reads(db).history_snapshot() as snapshot:
        return snapshot.owned_lineage(session_id, profile)


def _skill_signature(info, ledger_updates):
    from tools.skill_ledger import TRANSIENT_DIRS
    path = info.get("skill_md_path")
    if not path:
        return None, None
    root = Path(path).parent
    records, newest = [], 0
    for file in sorted(root.rglob("*")):
        if any(part in TRANSIENT_DIRS for part in file.relative_to(root).parts):
            continue
        if file.is_file():
            stat = file.stat()
            records.append([file.relative_to(root).as_posix(), _file_hash(file, stat),
                            stat.st_mtime_ns])
            newest = max(newest, stat.st_mtime_ns, ledger_updates.get(str(file), 0))
    if not records:
        return None, None
    return digest(records), datetime.fromtimestamp(newest / 1e9, UTC).isoformat()


def catalog_metadata(cat, skills, *, profile, scope, since_revision, successful):
    from tools.skill_ledger import list_entries
    ledger_updates = {}
    for entry in list_entries():
        try:
            timestamp = int(datetime.fromisoformat(entry["ts"]).timestamp() * 1e9)
        except (ValueError, KeyError, TypeError):
            continue
        for item in entry.get("after", []):
            ledger_updates.setdefault(item.get("path"), timestamp)
    signatures, entries = {}, []
    for slash, description in dict(cat.pairs).items():
        kind = "skill" if slash in skills else "command"
        signature, updated = _skill_signature(cat.skill_sources.get(slash, {}), ledger_updates) if kind == "skill" else (None, None)
        identity = f"{kind}:{slash}"
        signatures[identity] = signature
        entries.append({"id": identity, "slash": slash, "kind": kind, "description": description,
                        "icon": None, "is_new": None, "updated_at": updated, "mobile_action": None})
    # Include descriptions and command availability, not badges or observation time.
    revision = digest([scope, signatures, cat.pairs])
    with _CATALOG_LOCK:
        history = _CATALOGS.get(scope, OrderedDict())
        previous = history.get(since_revision) if since_revision is not None else next(reversed(history.values()), None)
        if successful and previous is not None:
            for entry in entries:
                signature = signatures[entry["id"]]
                if signature is not None:
                    entry["is_new"] = previous.get(entry["id"]) != signature
        if successful:
            history[revision] = signatures
            history.move_to_end(revision)
            while len(history) > 16:
                history.popitem(last=False)
            _CATALOGS[scope] = history
            _CATALOGS.move_to_end(scope)
            while len(_CATALOGS) > 128:
                _CATALOGS.popitem(last=False)
    return {"catalog_version": 1, "profile": profile, "revision": revision if successful else "",
            "observed_at": datetime.now(UTC).isoformat(), "entries": entries}


def start_position(chain, high_water):
    """Global search walks newest-first from just above the high-water mark; a chat walks oldest-first."""
    return 0 if chain is not None else high_water + 1


@dataclass(frozen=True)
class _LineageIndex:
    logical_ids: dict[int, str]
    generation: str


_LINEAGE_INDEXES = OrderedDict()
_LINEAGE_INDEX_LOCK = threading.Lock()


def _lineage_index(snapshot, home, chain):
    """Row-to-logical map for one lineage, reused until that lineage changes.

    Long legacy chats take seconds to map, so search-as-you-type would otherwise
    rebuild the same map on every keystroke and run out of its budget."""
    generation = digest(snapshot.generation_data(chain))
    key = (tuple(_store_identity(home)), tuple(chain), generation)
    with _LINEAGE_INDEX_LOCK:
        cached = _LINEAGE_INDEXES.get(key)
        if cached is not None:
            _LINEAGE_INDEXES.move_to_end(key)
            return cached
    index = _LineageIndex({r["row_id"]: str(r["logical_id"]) for r in snapshot.lineage_rows(chain)}, generation)
    with _LINEAGE_INDEX_LOCK:
        _LINEAGE_INDEXES[key] = index
        while len(_LINEAGE_INDEXES) > 64:
            _LINEAGE_INDEXES.popitem(last=False)
    return index


def _display_messages(messages, home):
    from hermes_cli.web_routers.sessions import _project_for_display
    return _project_for_display(messages, home=home, inline_images=False)


def _snippet(text, query):
    terms = [token.strip('"').rstrip("*") for token in re.findall(r'"[^"]*"|\S+', query)
             if token.upper() not in {"AND", "OR", "NOT", "NEAR"}]
    terms = [term for term in terms if term]
    pattern = re.compile("|".join(re.escape(term) for term in terms), re.IGNORECASE) if terms else None
    first = pattern.search(text) if pattern else None
    start = max(0, first.start() - 120) if first else 0
    snippet = text[start:start + 400]
    ranges = [{"start": len(snippet[:m.start()].encode("utf-16-le")) // 2,
               "length": len(m.group().encode("utf-16-le")) // 2} for m in pattern.finditer(snippet)] if pattern else []
    return snippet, ranges


def _search_batch(snapshot, home, hits, profile, cache, representatives, query):
    batches = {}
    for hit in hits:
        sid = hit["session_id"]
        if sid not in cache:
            try:
                chain = snapshot.owned_lineage(sid, profile)
                for member in chain:
                    cache[member] = chain
            except ValueError:
                cache[sid] = None
        if cache[sid] is not None:
            batches.setdefault(tuple(cache[sid]), []).append(hit)
    selected = {}
    for chain, candidates in batches.items():
        if chain not in representatives:
            representatives[chain] = _lineage_index(snapshot, home, chain)
        logical_ids = representatives[chain].logical_ids
        ids = [hit["id"] for hit in candidates if hit["id"] in logical_ids]
        if not ids:
            continue
        for message in _display_messages(snapshot.messages(ids), home):
            if message.get("display_kind") == "hidden":
                continue
            text = snapshot.search_text(message.get("display_content", message.get("content")))
            snippet, ranges = _snippet(text, query)
            if "display_content" in message and not ranges:
                continue
            selected[message["id"]] = (chain, {
                "message_id": str(message["id"]), "logical_id": logical_ids[message["id"]],
                "source_session_id": message["session_id"], "role": message["role"],
                "snippet": snippet, "ranges": ranges})
    return selected


def _metadata_search(snapshot, profile, query, offset, limit):
    ids = snapshot.metadata_ids(query, offset, limit + 1)
    groups = {}
    for key in ids[:limit]:
        try:
            chain = snapshot.owned_lineage(key, profile)
        except ValueError:
            continue
        groups[chain[0]] = {"session_id": chain[-1], "lineage_root": chain[0], "matches": [], "match_count": None}
    return list(groups.values()), offset + limit if len(ids) > limit else None


_SEARCHES = {}
_SEARCH_LOCK = threading.Lock()
_REVISIONS = OrderedDict()
_SEARCH_BUDGET = 1.5


@contextmanager
def _search_snapshot(db, principal, home):
    cancelled = threading.Event()
    key = (principal, str(home))
    with _SEARCH_LOCK:
        previous = _SEARCHES.get(key)
        if previous is not None:
            previous.set()
        _SEARCHES[key] = cancelled
    deadline = time.monotonic() + _SEARCH_BUDGET
    try:
        with mobile_reads(db).history_snapshot() as snapshot:
            snapshot.cancel_when(lambda: cancelled.is_set() or time.monotonic() >= deadline)
            try:
                yield snapshot, deadline, cancelled
            finally:
                snapshot.cancel_when(None)
    finally:
        with _SEARCH_LOCK:
            if _SEARCHES.get(key) is cancelled:
                del _SEARCHES[key]


def _revision_scope(principal, profile, home):
    return ["lineage-revision", principal, profile, str(home), _store_identity(home)]


def _store_identity(home):
    stat = (home / "state.db").stat()
    return [stat.st_dev, stat.st_ino]


def search(db, home, params, principal):
    query = params["query"]
    if not query.strip():
        raise ValueError("query is empty")
    try:
        with _search_snapshot(db, principal, home) as (snapshot, deadline, cancelled):
            return _search_page(snapshot, home, params, principal, deadline, cancelled)
    except HistoryInterrupted as exc:
        raise LiveConflict("search superseded or budget exceeded; retry the page") from exc


def _search_page(snapshot, home, params, principal, deadline, cancelled):
    profile, query = params["profile"], params["query"]
    target = params.get("session_id")
    target_chain = snapshot.owned_lineage(target, profile) if target else None
    target_generation = digest(snapshot.generation_data(target_chain)) if target_chain else None
    scope = ["search", principal, profile, str(home), query, target, _store_identity(home)]
    if params.get("cursor"):
        phase, high_water, after, search_id = cursor_decode(params["cursor"], scope)
    else:
        high_water = snapshot.high_water()
        phase, after = "messages", start_position(target_chain, high_water)
        search_id = secrets.token_hex(16)
    revision_scope = _revision_scope(principal, profile, home)
    revision = digest([revision_scope, query, target, high_water, search_id])
    revision_key = (digest(revision_scope), revision)
    with _SEARCH_LOCK:
        observed = _REVISIONS.get(revision_key)
    if params.get("cursor") and observed is None:
        raise LiveConflict("search observation expired; search again")
    observed = dict(observed or {})
    limit = params.get("limit", 20)
    groups, cache, representatives, consumed, matched = {}, {}, {}, 0, 0
    if target_chain:
        cache.update({sid: target_chain for sid in target_chain})
    next_position = None
    if phase == "messages":
        prefix = snapshot.search_prefix(query)
        while consumed < 1000 and time.monotonic() < deadline - 0.15:
            batch = min(64, 1000 - consumed)
            try:
                hits, examined, exhausted = snapshot.candidates(
                    prefix, target_chain, after, high_water,
                    deadline=deadline, cancelled=cancelled, batch=batch)
            except HistoryInterrupted:
                if cancelled.is_set():
                    raise
                next_position = ["messages", high_water, after, search_id]
                break
            # Finish fetched work so its lineage indexes and scan position survive the deadline.
            snapshot.cancel_when(cancelled.is_set)
            try:
                selected = _search_batch(snapshot, home, hits, profile, cache, representatives, query)
            finally:
                snapshot.cancel_when(lambda: cancelled.is_set() or time.monotonic() >= deadline)
            for hit in hits:
                after = hit["id"]
                value = selected.get(hit["id"])
                if value is not None:
                    chain, match = value
                    group = groups.setdefault(chain[0], {"session_id": chain[-1], "lineage_root": chain[0],
                                                          "matches": [], "match_count": None})
                    group["matches"].append(match)
                    matched += 1
                if matched >= limit:
                    next_position = ["messages", high_water, after, search_id]
                    break
            if matched >= limit:
                break
            after = examined
            consumed += batch
            if exhausted:
                next_position = ["metadata", high_water, 0, search_id] if target is None else None
                break
            next_position = ["messages", high_water, after, search_id]
        else:
            next_position = ["messages", high_water, after, search_id]
        results = list(groups.values())
    else:
        results, next_offset = _metadata_search(snapshot, profile, query, after, limit)
        next_position = ["metadata", high_water, next_offset, search_id] if next_offset is not None else None
    if not results and next_position == ["metadata", high_water, 0, search_id]:
        results, next_offset = _metadata_search(snapshot, profile, query, 0, limit)
        next_position = ["metadata", high_water, next_offset, search_id] if next_offset is not None else None
    snapshot.cancel_when(None)
    if cancelled.is_set():
        raise LiveConflict("search superseded")
    if snapshot.replaced():
        raise LiveConflict("history store replaced; search again")
    generations = {digest(chain): index.generation for chain, index in representatives.items()}
    if target_chain:
        generations[digest(tuple(target_chain))] = target_generation
    generations.update(observed)
    with _SEARCH_LOCK:
        _REVISIONS[revision_key] = generations
        _REVISIONS.move_to_end(revision_key)
        while len(_REVISIONS) > 512:
            _REVISIONS.popitem(last=False)
    return {"version": 1, "profile": profile, "query": query, "revision": revision,
            "results": results, "next_cursor": cursor_encode(scope, next_position) if next_position else None}


def window(db, home, params, principal):
    with mobile_reads(db).history_snapshot() as snapshot:
        chain = snapshot.owned_lineage(params["session_id"], params["profile"])
        revision_key = (digest(_revision_scope(principal, params["profile"], home)), params["expected_revision"])
        with _SEARCH_LOCK:
            generations = _REVISIONS.get(revision_key, {})
        generation = digest(snapshot.generation_data(chain))
        if generations.get(digest(tuple(chain))) != generation:
            raise LiveConflict("history changed in this conversation; search again")
        anchor = int(params["message_id"])
        if anchor > 2**63 - 1:
            raise ValueError("message ID is outside the stored row-ID range")
        scope = ["window", principal, params["profile"], str(home), params["session_id"], str(anchor), generation]
        limit = params.get("limit", 100)
        index = [r["row_id"] for r in snapshot.lineage_rows(chain)]
        if anchor not in index:
            raise ValueError("message unavailable or no longer representative")
        start = index.index(anchor)
        end = min(len(index), start + limit)
        if params.get("cursor"):
            start, end = cursor_decode(params["cursor"], scope)
        ids = index[start:end]
        messages = _display_messages(snapshot.messages(ids), home)
        if snapshot.replaced():
            raise LiveConflict("history store replaced; search again")
    return {"version": 1, "profile": params["profile"], "session_id": chain[-1], "revision": params["expected_revision"],
            "anchor_message_id": str(anchor), "messages": messages, "offset": None,
            "older_cursor": cursor_encode(scope, [max(0, start - limit), start]) if start else None,
            "newer_cursor": cursor_encode(scope, [end, min(len(index), end + limit)]) if end < len(index) else None}
