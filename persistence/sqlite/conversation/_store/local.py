"""Local conversation lineages: owners, segments and receipts."""


import json
import threading
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from persistence.sqlite._schema_ddl import (
    LOCAL_LINEAGE_LEN_EXPR, LOCAL_POLICY_GLOB_LITERAL, POLICY_PREFIX, local_policy_target_expr,
)


API_BINDING_PREFIX = 'gateway.api.binding.v1.'


API_DECLARED_PREFIX = 'gateway.api.conversation.v1.'


_LISTING_LINEAGES: ContextVar[tuple[object, dict] | None] = ContextVar('listing_lineages', default=None)


@contextmanager
def listing_lineage_scope(db):
    """Share only a readonly list request's identical reader/generation lineage work."""
    token = _LISTING_LINEAGES.set((db, {}))
    try:
        yield
    finally:
        _LISTING_LINEAGES.reset(token)


def _policy_target(raw):
    """Current physical target a creation receipt routes to; None for a malformed receipt, which
    then stays (its own reads already refuse it as ``storage_unavailable``) and cannot abort
    the delete of an unrelated session."""
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    entry = value.get('entry') if isinstance(value, dict) else None
    return entry.get('session_id') if isinstance(entry, dict) else None


def retire_local_receipts(conn, session_ids):
    """Deletion fence half for owner receipts. A local creation policy carries the launch request
    (``request_json``: a cron fire's job and raw prompt), so it goes exactly when its route does:
    when the receipt's current physical target is deleted (a pruned reset ancestor whose logical
    session lives on in a child keeps it). An API binding and the declared conversation key that
    resolves to it go with their id, so that key starts a fresh session."""
    targets = set(session_ids)
    if not targets:
        return
    # Covering partial index scan (idx_state_meta_local_policy_target) avoids reading
    # tens-of-KB receipt blobs into Python and calling json.loads() on every row.
    target_expr = local_policy_target_expr('value')
    gone = [key for (key,) in conn.execute(
        f"SELECT key FROM state_meta WHERE key GLOB {LOCAL_POLICY_GLOB_LITERAL} "
        f"AND {target_expr} IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(targets)),),
    )]
    gone += [key for key, value in conn.execute('SELECT key,value FROM state_meta WHERE key GLOB ?',
                                                (API_DECLARED_PREFIX + '*',)) if value in targets]
    gone += [API_BINDING_PREFIX + sid for sid in targets]
    from ..._state.common import LEGACY_QUEUE_RECEIPT_PREFIX
    gone += [key for key, target in conn.execute(
        "SELECT key, CASE WHEN json_valid(value) THEN json_extract(value, '$.session_id') END "
        'FROM state_meta WHERE key GLOB ?', (LEGACY_QUEUE_RECEIPT_PREFIX + '*',)) if target in targets]
    conn.executemany('DELETE FROM state_meta WHERE key=?', [(key,) for key in gone])


def local_lineage_owner(conn, session_id):
    """The creation id whose receipt lineage holds physical segment *session_id* (a reset or
    compression child, which carries the owner as ``chat_id``); *session_id* itself otherwise."""
    row = conn.execute('SELECT chat_id FROM sessions WHERE id=?', (session_id,)).fetchone()
    owner = row[0] if row else None
    if not owner or owner == session_id:
        return session_id
    saved = conn.execute('SELECT value FROM state_meta WHERE key=?', (POLICY_PREFIX + owner,)).fetchone()
    try:
        lineage = json.loads(saved[0]).get('lineage') if saved else None
    except (TypeError, ValueError, AttributeError):
        return session_id
    return owner if isinstance(lineage, list) and session_id in lineage else session_id


def owned_lineage_ids(conn, session_id):
    """[session_id] for any row outside a local reset/compression lineage, else the whole
    conversation (*session_id* first). Any segment deletes as all of it: the owner's policy goes
    with its current target, and an earlier segment's gap breaks the lineage, so a lone segment
    delete strands the rest (and the owner's queued work) readable but never continuable."""
    return list(dict.fromkeys([session_id, *local_conversation_ids(conn, session_id)]))


def local_conversation_ids(conn, session_id):
    """Every row of the local conversation *session_id* belongs to: its creation id first, then
    each segment of the receipt lineage. A canonical reset never forks the logical session (one
    policy, FIFO and generation), so listing, delete and retirement treat these ids as one."""
    owner = local_lineage_owner(conn, session_id)
    saved = conn.execute('SELECT value FROM state_meta WHERE key=?', (POLICY_PREFIX + owner,)).fetchone()
    try:
        lineage = json.loads(saved[0]).get('lineage') if saved else None
    except (TypeError, ValueError, AttributeError):
        lineage = None
    if not isinstance(lineage, list):
        return [session_id]
    return list(dict.fromkeys([owner, *(sid for sid in lineage if isinstance(sid, str))]))


_LINEAGE_RECEIPTS = OrderedDict()
_RECEIPT_CACHE_LOCK = threading.Lock()


def _receipt_file_version(conn):
    scope = _LISTING_LINEAGES.get()
    if scope is None or not scope[0].read_only or conn.in_transaction:
        return None
    path = Path(scope[0].db_path).resolve()
    versions = []
    try:
        for candidate in (path, Path(str(path) + '-wal')):
            try:
                stat = candidate.stat()
            except FileNotFoundError:
                versions.append(None)
                continue
            versions.append((stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    except OSError:
        return None
    if versions[0] is None or versions[0][:2] != scope[0]._db_file_identity:
        return None
    return str(path), tuple(versions)


def _lineage_receipts(conn):
    """``[(owner, lineage)]`` for every receipt holding more than one segment."""
    index = conn.execute("SELECT sql FROM sqlite_master WHERE type='index' "
                         "AND name='idx_state_meta_local_lineage'").fetchone()
    version = _receipt_file_version(conn)
    if version is not None:
        with _RECEIPT_CACHE_LOCK:
            cached = _LINEAGE_RECEIPTS.get(version)
            if cached is not None:
                _LINEAGE_RECEIPTS.move_to_end(version)
                return [(owner, list(lineage)) for owner, lineage in cached]
    if index is not None and ' WHERE ' in (index[0] or '').upper():
        # The offline accelerator (``hermes_state_listing_indexes``) is a partial index under the same
        # name: its literal predicate lets SQLite prove membership.
        rows = conn.execute(
            "SELECT value FROM state_meta INDEXED BY idx_state_meta_local_lineage "
            "WHERE key GLOB 'gateway.local_policy.v1:*' "
            "AND json_valid(value) AND json_array_length(value, '$.lineage') > 1 ORDER BY key")
    else:
        # Same rows as the predicate above, phrased as the declared expression index
        # (idx_state_meta_local_lineage, LOCAL_LINEAGE_INDEX_SQL) so it is an index seek where it exists.
        rows = conn.execute(f"SELECT value FROM state_meta WHERE {LOCAL_LINEAGE_LEN_EXPR} > 1")
    receipts = []
    for (raw,) in rows:
        receipt = json.loads(raw)
        owner, lineage = receipt.get('session_id'), receipt.get('lineage')
        if isinstance(owner, str) and all(isinstance(sid, str) for sid in lineage):
            receipts.append((owner, lineage))
    if version is not None and version == _receipt_file_version(conn):
        identities = [value for owner, lineage in receipts for value in (owner, *lineage)]
        if len(identities) <= 4096 and sum(map(len, identities)) <= 65536:
            with _RECEIPT_CACHE_LOCK:
                _LINEAGE_RECEIPTS[version] = tuple((owner, tuple(lineage)) for owner, lineage in receipts)
                _LINEAGE_RECEIPTS.move_to_end(version)
                while len(_LINEAGE_RECEIPTS) > 16:
                    _LINEAGE_RECEIPTS.popitem(last=False)
    return receipts


def local_lineage_index(conn):
    """``(superseded, heads)`` for listing a local conversation as one row, as
    ``acp_adapter.catalog`` does: a canonical reset keeps the creation id as the owner and moves the
    transcript to a child, so every segment is one conversation. ``superseded`` holds the listable
    roots of earlier reset segments (filtered in SQL, before paging); ``heads`` maps the latest
    reset segment to ``(owner, lineage)`` for the row that represents the conversation. A delete
    of that row removes the whole lineage (``hermes_state_mutation_guards.delete_targets``)."""
    superseded, heads = set(), {}
    for owner, lineage in _lineage_receipts(conn):
        marks = ','.join('?' * len(lineage))
        ended = dict(conn.execute(f'SELECT id,end_reason FROM sessions WHERE id IN ({marks})', lineage).fetchall())
        starts = [sid for i, sid in enumerate(lineage) if i == 0 or ended.get(lineage[i - 1]) == 'session_reset']
        superseded.update(starts[:-1])
        heads[starts[-1]] = (owner, lineage)
    return superseded, heads

def _lineage_version(conn):
    # data_version sees OTHER connections' commits; total_changes sees this connection's writes.
    return conn.total_changes, conn.execute('PRAGMA main.data_version').fetchone()[0]


def _copy_lineage_index(value):
    superseded, heads = value
    return set(superseded), {key: (owner, list(lineage)) for key, (owner, lineage) in heads.items()}


def _cached_local_lineage_index(db, conn):
    # Owned by this SessionDB, not a process-global path/id cache. Bound retained connections
    # across read-pool churn and close/reopen; a closed/replaced connection cannot match a new one.
    cache, lock = db.__dict__.setdefault('_local_lineage_cache', (OrderedDict(), threading.Lock()))
    if conn.in_transaction:
        # A snapshot or uncommitted answer must never outlive its transaction (including rollback).
        with lock:
            cache.pop(conn, None)
        return local_lineage_index(conn)
    version = _lineage_version(conn)
    with lock:
        saved = cache.get(conn)
        if saved is not None and saved[0] == version:
            cache.move_to_end(conn)
            return _copy_lineage_index(saved[1])
    value = local_lineage_index(conn)
    # A concurrent writer may commit between the receipt scan and the end_reason reads. Never
    # publish that in-flight projection as a stable cache entry; the next call must rebuild it.
    if not conn.in_transaction and _lineage_version(conn) == version:
        with lock:
            cache[conn] = (version, value)
            cache.move_to_end(conn)
            if len(cache) > 8:
                cache.popitem(last=False)
    return _copy_lineage_index(value)


def exclude_superseded_segments(db, where_clauses, params):
    """Drop earlier reset segments from a listing or count query (one conversation, one row),
    in SQL before paging; returns ``heads`` for :func:`annotate_local_lineages`."""
    with db._read_ctx() as conn:
        scope = _LISTING_LINEAGES.get()
        if scope is not None and scope[0] is db and db.read_only:
            cache = scope[1]
            key = (conn, _lineage_version(conn))
            if conn.in_transaction or key not in cache:
                cache.clear()
                value = local_lineage_index(conn)
                if not conn.in_transaction and _lineage_version(conn) == key[1]:
                    cache[key] = value
            else:
                value = cache[key]
            superseded, heads = _copy_lineage_index(value)
        else:
            superseded, heads = _cached_local_lineage_index(db, conn)
    if superseded:
        where_clauses.append("s.id NOT IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(sorted(superseded)))
    return heads


def annotate_local_lineages(sessions, heads):
    """Name every segment on the conversation's representative row (``_lineage_ids``, which the
    Desktop matches deletes, tombstones and stored ids against). ``_lineage_root_id`` stays the
    compression root: pins and archive flags live on the listed segment's own chain."""
    for row in sessions:
        found = heads.get(row.get('_lineage_root_id') or row['id'])
        if found is not None:
            row['_lineage_ids'] = list(dict.fromkeys([*found[1], *(row.get('_lineage_ids') or ())]))
    return sessions
