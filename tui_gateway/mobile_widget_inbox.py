"""Bounded, read-only Inbox pages under an explicit widget profile grant."""

import base64
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import sys
from threading import Lock
import time

from persistence.conversation.mobile import widget_source_eligible
from persistence.conversation.sessions import SessionOrder, SessionQuery, SessionWindow
from persistence_assembly import mobile_reads, open_persistence_reader

from .inbox_summaries import (
    page_attention,
    read_widget_attention_sidecar,
    sidecar_page_attention,
    summary_scope,
)


@dataclass
class _Projection:
    signature: tuple
    rows: list
    replies: dict
    attention: dict | None = None
    items: list | None = None
    revision: str | None = None
    stamp: tuple | None = None


_MAX_PROJECTIONS = 32
_MAX_CUTS_PER_HOME = 4
_MAX_CUTS_TOTAL = 32
_MAX_EXPIRED_CUTS = 64
_CUT_TTL_SECONDS = 60
# Keep the default page size at 100 for shipped Ava 3.31.2 clients; newer clients
# opt into negotiated page_size up to MAX_PAGE_SIZE via query parameter.
DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 500

# Process-local, bounded by served stores; never retains a connection or grant.
_PROJECTIONS = OrderedDict()
_CUTS = OrderedDict()
_EXPIRED_CUTS = OrderedDict()
_HOME_LOCKS: dict[Path, Lock] = {}
_PROJECTION_LOCK = Lock()


def _home_lock(home: Path) -> Lock:
    with _PROJECTION_LOCK:
        lock = _HOME_LOCKS.get(home)
        if lock is None:
            lock = Lock()
            _HOME_LOCKS[home] = lock
        return lock


class WidgetInboxChanged(RuntimeError):
    """The client must keep its last good projection and retry from page one."""


def profile_home(profile, *, hermes_home=None):
    from hermes_cli.profiles import validate_profile_name
    validate_profile_name(profile)
    if hermes_home is not None:
        base = Path(hermes_home).resolve()
        home = base if profile == "default" else (base / "profiles" / profile).resolve()
    elif "tui_gateway.server" in sys.modules:
        server = sys.modules["tui_gateway.server"]
        home = Path(server._profile_home(profile) or server._hermes_home).resolve()
    else:
        from hermes_constants import get_hermes_home
        base = Path(get_hermes_home()).resolve()
        home = base if profile == "default" else (base / "profiles" / profile).resolve()
    if not (home / "state.db").is_file():
        raise FileNotFoundError("profile state unavailable")
    return home


def _revision(items):
    # Bind every page to the ordered Inbox projection, not unrelated DB/WAL writes.
    return hashlib.sha256(json.dumps(items, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _validated_page_size(page_size) -> int:
    if page_size is None:
        return DEFAULT_PAGE_SIZE
    if isinstance(page_size, bool) or type(page_size) is not int or not (1 <= page_size <= MAX_PAGE_SIZE):
        raise ValueError("invalid page_size")
    return page_size


def _cursor_value(cursor):
    try:
        if len(cursor) > 1024:
            raise ValueError("invalid cursor")
        value = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        offset = value["offset"]
        keys = set(value)
        if type(offset) is not int or offset < 0 or keys not in (
            {"offset", "grant", "revision", "epoch"},
            {"offset", "grant", "revision", "epoch", "page_size"},
        ):
            raise ValueError("invalid cursor")
        if "page_size" in value:
            _validated_page_size(value["page_size"])
    except (ValueError, KeyError, TypeError, UnicodeError) as error:
        raise ValueError("invalid cursor") from error
    if not isinstance(value['revision'], str):
        raise ValueError("invalid cursor")
    return value


def _cursor_offset(cursor, grant, revision, epoch, *, page_size=None):
    explicit_page_size = _validated_page_size(page_size) if page_size is not None else None
    if cursor is None:
        return 0, explicit_page_size if explicit_page_size is not None else DEFAULT_PAGE_SIZE
    value = _cursor_value(cursor)
    if (value["grant"], value["revision"], value["epoch"]) != (grant, revision, epoch):
        raise WidgetInboxChanged("Inbox changed between pages")
    cursor_page_size = value.get("page_size", DEFAULT_PAGE_SIZE)
    if explicit_page_size is not None and explicit_page_size != cursor_page_size:
        raise ValueError("invalid cursor")
    return value["offset"], cursor_page_size


def _replies(rows, signature):
    latest = {r[0]: (r[-2], r[-1]) for r in signature if r[-2] is not None}
    result = {}
    for row in rows:
        candidates = [latest[sid] for sid in row.get('_lineage_ids', [row['id']]) if sid in latest]
        if candidates:
            ident, at = max(candidates)
            read = row.get('last_read_at')
            unread = (isinstance(read, (int, float)) and math.isfinite(read) and read >= 0
                      and isinstance(at, (int, float)) and math.isfinite(at) and at > read)
            result[row['id']] = {'row_id': ident, 'at': at, 'unread': unread}
    return result


def _store_stamp(home):
    from utils import file_signature, mtime_is_racy
    stamps = []
    for name in ('state.db', 'state.db-wal'):
        try:
            stat = (home / name).stat()
        except FileNotFoundError:
            stamps.append(None)
            continue
        if mtime_is_racy(stat.st_mtime_ns):
            return None
        stamps.append(file_signature(stat))
    return tuple(stamps)


def _store_cut(home, revision, items):
    now = time.monotonic()
    key = (home, revision)
    with _PROJECTION_LOCK:
        _EXPIRED_CUTS.pop(key, None)
        _CUTS[key] = (now, items)
        _CUTS.move_to_end(key)
        same_home = [k for k in _CUTS if k[0] == home]
        while len(same_home) > _MAX_CUTS_PER_HOME:
            oldest = same_home.pop(0)
            _CUTS.pop(oldest, None)
        while len(_CUTS) > _MAX_CUTS_TOTAL:
            _CUTS.popitem(last=False)


def _retained(home, revision):
    with _PROJECTION_LOCK:
        now = time.monotonic()
        for key, (at, _) in list(_CUTS.items()):
            if not 0 <= now - at < _CUT_TTL_SECONDS:
                del _CUTS[key]
                _EXPIRED_CUTS[key] = now
                _EXPIRED_CUTS.move_to_end(key)
                while len(_EXPIRED_CUTS) > _MAX_EXPIRED_CUTS:
                    _EXPIRED_CUTS.popitem(last=False)
        entry = _CUTS.get((home, revision))
        if entry is not None:
            _CUTS.move_to_end((home, revision))
            return entry[1], revision
        if (home, revision) in _EXPIRED_CUTS:
            raise WidgetInboxChanged("Inbox cut expired; retry from page one")
        return None


def _projection(db, home, *, sidecar=None):
    # Opening a reader can materialize an empty WAL. Stamp after open but
    # before pinning so a post-pin commit cannot label this cut as current.
    db.ready()
    stamp = _store_stamp(home)
    reads = mobile_reads(db)
    with reads.widget_snapshot(track_signature=True):
        with _PROJECTION_LOCK:
            cut = _PROJECTIONS.get(home)
        signature = (
            cut.signature
            if cut is not None and stamp is not None and cut.stamp == stamp
            else reads.widget_signature()
        )
        if cut is None or cut.signature != signature:
            # The listing keeps the root source when it projects compression tips.
            # Empty sources would mean "all" to SessionQuery. Fall back to the
            # post-filter alone for pathological numbers of legacy spellings.
            sources = tuple(sorted({r[2] for r in signature if widget_source_eligible(r[2])}))
            rows = db.sessions.listing_rows(
                SessionQuery(order=SessionOrder.LAST_ACTIVE, settled="exclude",
                             sources=sources if len(sources) <= 900 else None),
                SessionWindow(limit=None), compact_rows=True, include_preview=False,
            ) if sources else []
            # Before replies, attention, revision and paging: a cron-only write must leave all four as they were.
            rows = [row for row in rows if widget_source_eligible(row.get("source"))]
            cut = _Projection(signature, rows, _replies(rows, signature))
        attention = (
            sidecar_page_attention(cut.rows, home, sidecar)
            if sidecar is not None
            else page_attention(cut.rows, home)
        )
        if cut.items is None or cut.attention != attention:
            cut.items = _items(cut.rows, cut.replies, attention)
            cut.revision = _revision(cut.items)
            cut.attention = attention
        cut.stamp = stamp if _store_stamp(home) == stamp else None
        _store_cut(home, cut.revision, cut.items)
        with _PROJECTION_LOCK:
            _PROJECTIONS[home] = cut
            _PROJECTIONS.move_to_end(home)
            while len(_PROJECTIONS) > _MAX_PROJECTIONS:
                _PROJECTIONS.popitem(last=False)
        return cut.items, cut.revision


def _items(rows, replies, attention):
    items = []
    for row in rows:
        if row.get("settled"):
            continue
        sid = row['id']
        items.append({"session_id": row.get('_lineage_root_id') or sid,
                      "title": row.get('title') or "Chat", "source": row.get('source'),
                      "archived": bool(row.get('archived')), "hidden": bool(row.get('hidden')),
                      "last_read_at": row.get('last_read_at'),
                      "reply": {k: v for k, v in replies.get(sid, {}).items() if k != 'preview'} or None,
                      "attention": attention.get(sid)})
    return items


def inbox_snapshot(store, token, cursor=None, *, page_size=None, read_plane=False, hermes_home=None):
    explicit_page_size = _validated_page_size(page_size) if page_size is not None else None
    grant = store.widget_inbox_grant(token)
    home = profile_home(grant['profile'], hermes_home=hermes_home)
    if str(home) != grant['home']:
        raise PermissionError("profile grant changed")
    path = home / "state.db"
    sidecar = None
    if read_plane:
        sidecar = read_widget_attention_sidecar(hermes_home)
        epoch = sidecar["boot_id"]
        coverage = {
            "profile": grant["profile"],
            "pending_scope": "process",
            "pending_complete": True,
            "pending_epoch": epoch,
            "replies_complete": True,
        }
    else:
        coverage = summary_scope(grant['profile'], replies_complete=True)
        epoch = coverage.get('pending_epoch')

    def _compute():
        if read_plane:
            with _home_lock(home), open_persistence_reader(path) as db:
                return _projection(db, home, sidecar=sidecar)
        from . import server
        with server._session_profile_runtime_scope({"profile_home": str(home)}, hydrate_secrets=False):
            with _home_lock(home), open_persistence_reader(path) as db:
                return _projection(db, home)

    if cursor is not None:
        value = _cursor_value(cursor)
        _cursor_offset(cursor, grant['grant_id'], value['revision'], epoch, page_size=explicit_page_size)
        retained = _retained(home, value['revision'])
        if retained is not None:
            items, revision = retained
        else:
            # Cross-process failover (:9121 <-> :9120) or cold process: recompute the
            # immutable projection and accept if its content revision matches the cursor.
            items, revision = _compute()
            if revision != value['revision']:
                raise WidgetInboxChanged("Inbox changed between pages")
    else:
        items, revision = _compute()

    if read_plane:
        sidecar_after = read_widget_attention_sidecar(hermes_home)
        if sidecar_after["boot_id"] != epoch:
            raise WidgetInboxChanged("Inbox changed while reading")
    elif summary_scope(grant['profile']).get('pending_epoch') != epoch:
        raise WidgetInboxChanged("Inbox changed while reading")
    # Revocation/profile switches during projection assembly must win.
    if store.widget_inbox_grant(token) != grant:
        raise WidgetInboxChanged("widget grant changed")
    offset, effective_page_size = _cursor_offset(
        cursor, grant['grant_id'], revision, epoch, page_size=explicit_page_size,
    )
    more = len(items) > offset + effective_page_size
    items = items[offset:offset + effective_page_size]
    if more:
        cursor_payload = {
            "offset": offset + len(items),
            "grant": grant['grant_id'],
            "revision": revision,
            "epoch": epoch,
        }
        if effective_page_size != DEFAULT_PAGE_SIZE:
            cursor_payload["page_size"] = effective_page_size
        next_cursor = base64.urlsafe_b64encode(json.dumps(cursor_payload).encode()).decode()
    else:
        next_cursor = None
    return {"protocol_version": 2, "installation_id": grant['installation_id'],
            "connection_id": grant['connection_id'], "profile": grant['profile'],
            "grant_id": grant['grant_id'], "revision": revision,
            "generated_at": store.clock(), "offset": offset, "next_cursor": next_cursor,
            "inbox_summary_scope": coverage, "items": items}
