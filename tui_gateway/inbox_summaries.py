"""Read-only Inbox projections; no runtime hydration or delivery enrollment."""
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import sys
import threading
from threading import Lock
import time

from persistence import PersistenceError
from persistence_assembly import mobile_reads, open_persistence_reader
from . import server_requests

SIDECAR_RELPATH = Path("runtime") / "widget-attention.json"
SIDECAR_MAX_AGE_SECONDS = 15.0
SIDECAR_HEARTBEAT_SECONDS = 5.0

_ATTENTION_PRIORITY = {"approval": 0, "clarify": 1, "input": 2}
_SIDECAR_PUBLISH_LOCK = Lock()
_RECENT_LIMIT = 512
# Replaced, never mutated. Keep the last successful cut through transient failures.
_published: dict | None = None
_published_target: Path | None = None
_failed = False
_PUBLISHER_LOCK = Lock()
_PUBLISHER: "_WidgetAttentionPublisher | None" = None


class WidgetAttentionSidecarUnavailable(RuntimeError):
    """Raised on the read plane when the runtime attention sidecar is missing or stale."""


def summary_scope(profile, *, replies_complete=None):
    server = sys.modules.get("tui_gateway.server")
    scope = {"profile": profile, "pending_scope": "process", "pending_complete": server is not None}
    if server is not None:
        scope["pending_epoch"] = server_requests.inbox_epoch()
    if replies_complete is not None:
        scope["replies_complete"] = replies_complete
    return scope


_WARNING_INTERVAL = 60

# Active-list requests can overlap on the dispatch pool.
_WARNING_LOCK = Lock()
_WARNING_AT = None


def _warn_unavailable(error):
    import logging
    import time
    # Bound warnings across the whole process, not per runtime or profile.
    global _WARNING_AT
    now = time.monotonic()
    with _WARNING_LOCK:
        if _WARNING_AT is not None and now - _WARNING_AT < _WARNING_INTERVAL:
            return
        _WARNING_AT = now
    logging.getLogger(__name__).warning('Inbox run summary unavailable (%s)', type(error).__name__)


def _runs_readonly(path, keys):
    import sqlite3
    from sqlite_support import read_only_db_uri
    db = sqlite3.connect(read_only_db_uri(path), uri=True)
    try:
        db.execute('PRAGMA query_only=ON')
        db.row_factory = sqlite3.Row
        rows = db.execute(f"""SELECT scope,run_id,status,updated_at FROM (
            SELECT scope,run_id,status,updated_at,
                   ROW_NUMBER() OVER (PARTITION BY scope ORDER BY started_at DESC,rowid DESC) AS position
            FROM runs WHERE scope IN ({','.join('?' for _ in keys)})
        ) WHERE position=1""", keys).fetchall()
        return {row['scope']: {'run_id': row['run_id'], 'status': row['status'], 'at': row['updated_at']} for row in rows}
    finally:
        db.close()


def live_projections(entries, launch_home):
    """One metadata/reply read per profile and one run read for the whole list."""
    import sqlite3
    from .mobile_session_scope import projection_destinations

    result = {sid: {} for sid, _key, _session in entries}
    groups, scopes = {}, {}
    for sid, key, session in entries:
        # A fresh runtime has no durable destination yet. It is not an error.
        if not session.get('session_key') and not getattr(session.get('agent'), 'session_id', None):
            continue
        home = Path(session.get('profile_home') or launch_home)
        groups.setdefault(home, []).append((sid, key, session))
    for home, members in groups.items():
        path = home / 'state.db'
        if not path.is_file():
            continue
        try:
            with open_persistence_reader(path) as db:
                profile = db.sessions.store_owner() or 'default'
                destinations = projection_destinations(db, profile, list(dict.fromkeys(key for _, key, _ in members)))
                roots = {dest['root']['id']: dest['root'] for dest in destinations.values()}
                replies = page_replies(db, list(roots.values()))
                parents = mobile_reads(db).thread_parents(
                    {key: dest['root']['_lineage_ids'] for key, dest in destinations.items()})
            for sid, key, session in members:
                dest = destinations.get(key)
                if dest is None:
                    # Live IDs can precede persistence or outlive deleted rows.
                    # Keep the live fallback; retry the projection on the next poll.
                    continue
                result[sid]['title'] = dest['title']
                result[sid]['thread_parent_id'] = parents.get(key)
                if reply := replies.get(dest['root']['id']):
                    result[sid]['last_assistant_reply'] = reply
                scopes[sid] = dest['scope'].key
        except (OSError, ValueError, sqlite3.Error, RuntimeError, PersistenceError) as error:
            _warn_unavailable(error.__cause__ if isinstance(error, PersistenceError) and error.__cause__ else error)
    path = Path(launch_home) / 'mobile-push' / 'outbox.sqlite3'
    if scopes and path.is_file():
        try:
            runs = _runs_readonly(path, list(set(scopes.values())))
            for sid, key in scopes.items():
                if key in runs:
                    result[sid]['latest_run'] = runs[key]
        except (OSError, sqlite3.Error) as error:
            _warn_unavailable(error)
    return result


def live_items(snapshot, current_sid=""):
    from tui_gateway import server
    entries = [(sid, server._session_lookup_key(session, fallback=sid), session) for sid, session in snapshot]
    projections = live_projections(entries, server._hermes_home)
    return [server._session_live_item(sid, session, current_sid, projection=projections[sid])
            for sid, _, session in entries]


def latest_run(session, launch_home, stored_id):
    """Choose the canonical-bot or ordinary producer scope explicitly."""
    return live_projections([('', stored_id, session)], launch_home)[''].get('latest_run')


def page_replies(db, rows):
    """One indexed message query for this page's already-resolved compression chains."""
    lineages = {row["id"]: row.get("_lineage_ids") or [row["id"]] for row in rows}
    read_markers = {row["id"]: row.get("last_read_at") for row in rows}
    ids = list({sid for chain in lineages.values() for sid in chain})
    if not ids:
        return {}
    by_id = mobile_reads(db).reply_heads(ids)
    result = {}
    for key, chain in lineages.items():
        candidates = [by_id[sid] for sid in chain if sid in by_id]
        if candidates:
            final = max(candidates, key=lambda r: r["id"])
            # The read marker is lineage-stamped by Desktop's existing PATCH.
            # NULL means never tracked/read, not historical unread debt. Compare
            # the final reply itself, rather than newer user/tool activity.
            read_at = read_markers[key]
            reply_at = final["timestamp"]
            unread = (isinstance(read_at, (int, float)) and math.isfinite(read_at) and read_at >= 0
                      and isinstance(reply_at, (int, float)) and math.isfinite(reply_at) and reply_at > read_at)
            reply = {"row_id": final["id"], "at": reply_at, "unread": unread}
            preview = reply_preview(final["head"])
            if preview:
                reply["preview"] = preview
            result[key] = reply
    return result


def live_reply(session, launch_home, stored_id):
    """Project the durable reply without hydrating a runtime or creating a store."""
    import logging
    import sqlite3


    path = Path(session.get("profile_home") or launch_home) / "state.db"
    if not path.is_file():
        return None
    try:
        with open_persistence_reader(path) as db:
            chain = db.lineage.lineage(stored_id)
            if not chain:
                return None
            root = db.sessions.get(chain[0])
            if root is None:
                return None
            row = {"id": root.session_id, "last_read_at": root.last_read_at, "_lineage_ids": chain}
            return page_replies(db, [row]).get(root.session_id)
    except (OSError, sqlite3.Error, RuntimeError, PersistenceError) as error:
        logging.getLogger(__name__).warning("Inbox reply summary unavailable (%s)", type(error).__name__)
        return None


REPLY_PREVIEW_CHARS = 240


def reply_preview(text, limit=REPLY_PREVIEW_CHARS):
    """Plain one-paragraph glance at a reply: markdown markers and whitespace collapsed,
    cut at a word boundary. Bounded by the SQL head read; never the full message."""
    if not isinstance(text, str):
        return None

    body = re.sub(r"```.*?(```|$)", " ", text, flags=re.DOTALL)  # drop fenced code
    body = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", body)  # images
    body = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", body)  # links -> text
    body = re.sub(r"(?m)^\s*MEDIA:[^\n]*$", "", body)
    lines = []
    for line in body.splitlines():
        heading = re.match(r"^\s{0,3}#{1,6}\s+", line)
        line = re.sub(r"^\s{0,3}(#{1,6}|>|[-*+]|\d+[.)])\s+", "", line)
        line = re.sub(r"[*`]{1,3}", "", line)
        # Paired emphasis/strike markers only: underscores within identifiers
        # and an unpaired home-directory tilde are ordinary text.
        line = re.sub(r"(?<!\w)_{1,3}(\S(?:.*?\S)?)_{1,3}(?!\w)", r"\1", line)
        line = re.sub(r"~~(\S(?:.*?\S)?)~~", r"\1", line)
        line = line.strip()
        if heading and line and line[-1] not in ".!?:;":
            line += "."
        lines.append(line)
    body = " ".join(" ".join(lines).split())
    if not body:
        return None
    if len(body) <= limit:
        return body
    cut = body[:limit].rsplit(" ", 1)[0].rstrip(",;:.-")
    return (cut or body[:limit]) + "…"


def _merge_attention_parts(parts):
    if len(parts) == 1:
        return parts[0]
    return {
        "kind": min((part["kind"] for part in parts), key=_ATTENTION_PRIORITY.__getitem__),
        "count": sum(part["count"] for part in parts),
        "revision": hashlib.sha256("".join(sorted(part["revision"] for part in parts)).encode()).hexdigest(),
    }


def page_attention(rows, home):
    """Only an already-loaded native supervisor can lend process-local evidence."""
    server = sys.modules.get("tui_gateway.server")
    if server is None:
        return {}
    ids = {row["id"] for row in rows}
    resolved_home = Path(home).resolve()
    bindings = {sid: server._session_lookup_key(session, fallback=sid)
                for sid, session in list(server._sessions.items())
                if not session.get("_finalized")
                and Path(session.get("profile_home") or server._hermes_home).resolve() == resolved_home
                and server._session_lookup_key(session, fallback=sid) in ids}
    summaries = server_requests.attention_summaries(list(bindings))
    # Normally one runtime per stored id. If there are several, merge the actual
    # request sets rather than arbitrarily choosing a runtime.
    grouped = {}
    for sid, summary in summaries.items():
        grouped.setdefault(bindings[sid], []).append(summary)
    return {key: _merge_attention_parts(parts) for key, parts in grouped.items()}


def widget_attention_sidecar_path(hermes_home=None) -> Path:
    """Return ``<hermes_home>/runtime/widget-attention.json`` (strictly outside tmp/ and cache/)."""
    if hermes_home is not None:
        base = Path(hermes_home)
    else:
        server = sys.modules.get("tui_gateway.server")
        if server is not None and getattr(server, "_hermes_home", None):
            base = Path(server._hermes_home)
        else:
            from hermes_constants import get_hermes_home
            base = Path(get_hermes_home())
    return base.resolve() / SIDECAR_RELPATH


def collect_attention_by_home() -> dict:
    """Collect metadata-only pending attention grouped by resolved profile home."""
    server = sys.modules.get("tui_gateway.server")
    if server is None:
        return {}
    live_to_target = {}
    for sid, session in list(server._sessions.items()):
        if session.get("_finalized"):
            continue
        home_key = str(Path(session.get("profile_home") or server._hermes_home).resolve())
        stored_id = server._session_lookup_key(session, fallback=sid)
        live_to_target[sid] = (home_key, stored_id)
    if not live_to_target:
        return {}
    summaries = server_requests.attention_summaries(list(live_to_target))
    grouped: dict[str, dict[str, list]] = {}
    for sid, summary in summaries.items():
        home_key, stored_id = live_to_target[sid]
        grouped.setdefault(home_key, {}).setdefault(stored_id, []).append(summary)
    return {
        home_key: {stored_id: _merge_attention_parts(parts) for stored_id, parts in by_sid.items()}
        for home_key, by_sid in grouped.items()
        if by_sid
    }


def build_widget_attention_sidecar_payload(*, now: float | None = None) -> dict:
    """Build the JSON payload for ``runtime/widget-attention.json``."""
    return {
        "schema_version": 1,
        "boot_id": server_requests.boot_id(),
        "attention_generation": server_requests.attention_generation(),
        "published_at": time.time() if now is None else float(now),
        "pid": os.getpid(),
        "by_home": collect_attention_by_home(),
    }


def _next_publication(previous, *, now=None):
    payload = build_widget_attention_sidecar_payload(now=now)
    if previous is None or previous["boot_id"] != payload["boot_id"]:
        previous = {}
    old, new = previous.get("by_home", {}), payload["by_home"]
    seq = previous.get("publish_seq", 0) + int(old != new)
    recent = previous.get("recent_changed", {}).copy()
    floors = previous.get("oldest_covered_seq", {}).copy()
    changed = {}
    for home in old.keys() | new.keys():
        before, after = old.get(home, {}), new.get(home, {})
        ids = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
        if not ids:
            continue
        changed[home] = ids
        # Reinsert an updated key at the end, preserving sequence order even
        # when several ids change in the same publication.
        history = {sid: n for sid, n in recent.get(home, {}).items() if sid not in ids}
        history.update(dict.fromkeys(sorted(ids), seq))
        floor = floors.get(home, 0)
        for sid in list(history)[:max(0, len(history) - _RECENT_LIMIT)]:
            floor = history.pop(sid)
        recent[home], floors[home] = history, floor
    payload.update(publish_seq=seq, recent_changed=recent, oldest_covered_seq=floors)
    return payload, changed


def _write_sidecar(target, payload):
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = target.parent / f".widget-attention.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True, separators=(",", ":"))
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _unlink_sidecar(target):
    try:
        target.unlink(missing_ok=True)
    except OSError:
        logging.getLogger(__name__).warning("Could not invalidate widget attention sidecar")


def publish_widget_attention_sidecar(hermes_home=None, *, now: float | None = None) -> Path:
    """Serialize collection, atomic replacement, cursor commit and subscriber wake in that order."""
    target = widget_attention_sidecar_path(hermes_home)
    with _SIDECAR_PUBLISH_LOCK:
        _publish_locked(target, now=now)
    return target


def _publish_locked(target, *, now=None):
    from . import session_change_cursor

    global _published, _published_target, _failed
    if target != _published_target:
        _published, _published_target = None, target
    changed = {}
    try:
        payload, changed = _next_publication(_published, now=now)
        _write_sidecar(target, payload)
    except Exception:
        _failed = True
        _unlink_sidecar(target)
        session_change_cursor.attention_publication(changed, None)
        raise
    _published, _failed = payload, False
    session_change_cursor.attention_publication(changed, (payload["boot_id"], payload["publish_seq"]))


def gateway_attention_snapshot(*, with_cursor: bool):
    """A failed publisher has no usable cursor. Standalone dashboards have no sidecar owner."""
    global _published, _published_target, _failed
    with _SIDECAR_PUBLISH_LOCK:
        if _PUBLISHER is None:
            if not with_cursor or sys.modules.get("tui_gateway.server") is None:
                return None
            target = widget_attention_sidecar_path()
            if target != _published_target:
                _published, _published_target, _failed = None, target, False
            if not _failed:
                _published, _ = _next_publication(_published)
        if _failed or _published is None or time.time() - _published["published_at"] > SIDECAR_MAX_AGE_SECONDS:
            # Fall back to live evidence without certifying a delta checkpoint.
            return None
        return _published


def attention_changed(sid: str) -> None:
    publisher = _PUBLISHER
    if publisher is not None:
        publisher._publish_safe()
    else:
        # The RPC-only supervisor has no HTTP publisher.
        from .session_change_cursor import note_runtime_session
        note_runtime_session(sid)


def _valid_history(data):
    seq = data.get("publish_seq")
    recent, floors = data.get("recent_changed"), data.get("oldest_covered_seq")
    if type(seq) is not int or seq < 0 or not isinstance(recent, dict) or not isinstance(floors, dict):
        return False
    if recent.keys() != floors.keys() or not data["by_home"].keys() <= recent.keys():
        return False
    for home, ids in recent.items():
        floor = floors[home]
        if not home or type(floor) is not int or not 0 <= floor <= seq:
            return False
        if not isinstance(ids, dict) or not 0 < len(ids) <= _RECENT_LIMIT:
            return False
        if any(not sid or type(n) is not int or not floor <= n <= seq or n == 0 for sid, n in ids.items()):
            return False
    return True


def _valid_summaries(by_home):
    for home, entries in by_home.items():
        if not home or not isinstance(entries, dict):
            return False
        for sid, item in entries.items():
            if not sid or not isinstance(item, dict) or set(item) != {"kind", "count", "revision"}:
                return False
            if not isinstance(item["kind"], str) or item["kind"] not in _ATTENTION_PRIORITY:
                return False
            if (type(item["count"]) is not int or item["count"] < 1
                    or not isinstance(item["revision"], str) or not item["revision"]):
                return False
    return True


def read_widget_attention_sidecar(
    hermes_home=None,
    *,
    max_age_seconds: float = SIDECAR_MAX_AGE_SECONDS,
    now: float | None = None,
) -> dict:
    """Read and validate ``runtime/widget-attention.json`` strictly read-only.

    Raises :class:`WidgetAttentionSidecarUnavailable` when missing, malformed, or stale (>15s).
    """
    target = widget_attention_sidecar_path(hermes_home)
    try:
        raw = target.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, TypeError, RecursionError) as error:
        raise WidgetAttentionSidecarUnavailable(f"widget attention sidecar unavailable: {error}") from error
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise WidgetAttentionSidecarUnavailable("widget attention sidecar schema invalid")
    boot = data.get("boot_id")
    gen = data.get("attention_generation")
    published_at = data.get("published_at")
    by_home = data.get("by_home")
    if (
        not isinstance(boot, str) or not boot or "." in boot or len(boot) > 48
        or type(gen) is not int or gen < 0
        or isinstance(published_at, bool) or not isinstance(published_at, (int, float))
        or not -1e20 < published_at < 1e20
        or not isinstance(by_home, dict) or not _valid_summaries(by_home) or not _valid_history(data)
    ):
        raise WidgetAttentionSidecarUnavailable("widget attention sidecar fields invalid")
    current = time.time() if now is None else float(now)
    age = current - float(published_at)
    if age > max_age_seconds or age < -60.0:
        raise WidgetAttentionSidecarUnavailable(f"widget attention sidecar stale ({age:.1f}s)")
    return data


def sidecar_page_attention(rows, home, sidecar: dict) -> dict:
    """Project per-session attention for *home* from a validated sidecar payload."""
    home_map = sidecar.get("by_home", {}).get(str(Path(home).resolve()))
    if not isinstance(home_map, dict) or not home_map:
        return {}
    ids = {row["id"] for row in rows}
    return {sid: dict(summary) for sid, summary in home_map.items() if sid in ids and isinstance(summary, dict)}


class _WidgetAttentionPublisher:
    """Loop-independent daemon thread that publishes ``runtime/widget-attention.json``."""

    def __init__(self, hermes_home=None, *, interval: float = SIDECAR_HEARTBEAT_SECONDS) -> None:
        from agent.memory_provider import spawn_context_thread

        self._target = widget_attention_sidecar_path(hermes_home)
        self._interval = max(0.05, float(interval))
        self._stop = threading.Event()
        self._thread = spawn_context_thread(
            self._run, name="widget-attention-sidecar", daemon=True
        )

    def start(self) -> None:
        self._publish_safe()
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with _SIDECAR_PUBLISH_LOCK:
            _unlink_sidecar(self._target)
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _publish_safe(self) -> None:
        with _SIDECAR_PUBLISH_LOCK:
            if self._stop.is_set():
                return
            try:
                _publish_locked(self._target)
            except Exception:  # health: allow BLE001 -- invalidate, then retry on the next heartbeat
                logging.getLogger(__name__).warning("Widget attention publication failed")

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            self._publish_safe()


def start_widget_attention_publisher(hermes_home=None, *, interval: float = SIDECAR_HEARTBEAT_SECONDS) -> None:
    """Start (or restart) the loop-independent sidecar publisher thread on :9120."""
    from hermes_cli.read_plane_mode import is_read_plane_only

    if is_read_plane_only():
        return
    global _PUBLISHER
    with _PUBLISHER_LOCK:
        if _PUBLISHER is not None:
            _PUBLISHER.stop()
        publisher = _WidgetAttentionPublisher(hermes_home=hermes_home, interval=interval)
        _PUBLISHER = publisher
        publisher.start()


def ensure_widget_attention_publisher(hermes_home=None) -> None:
    """Idempotently ensure the sidecar publisher is running on :9120."""
    from hermes_cli.read_plane_mode import is_read_plane_only

    if is_read_plane_only():
        return
    global _PUBLISHER
    with _PUBLISHER_LOCK:
        if _PUBLISHER is not None and _PUBLISHER._thread.is_alive():
            return
        publisher = _WidgetAttentionPublisher(hermes_home=hermes_home)
        _PUBLISHER = publisher
        publisher.start()


def stop_widget_attention_publisher() -> None:
    """Stop the background sidecar publisher thread cleanly."""
    global _PUBLISHER
    with _PUBLISHER_LOCK:
        if _PUBLISHER is not None:
            _PUBLISHER.stop()
            _PUBLISHER = None
