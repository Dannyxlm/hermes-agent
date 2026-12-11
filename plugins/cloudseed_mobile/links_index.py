"""Admitted link evidence and mixed queries over the existing deliverables cache."""
import base64
from collections import OrderedDict
import copy
import ipaddress
import threading
import json
import math
import mimetypes
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import time
from urllib.parse import urlsplit

from fastapi import HTTPException

from persistence.sqlite._state.holders import read_only_db_uri
from plugins.cloudseed_mobile.deliverables import MAX_REFERENCES, MAX_STRING, decode, delegate_child, is_image, strings, visible
from plugins.cloudseed_mobile.image_probe import probe_fd_dimensions
from plugins.cloudseed_mobile.workspace_files import digest, open_beneath, parts, suffix_allowed

# SQLite callbacks acquire Python's GIL, including while a projection owns it.
QUERY_PROGRESS_STEPS = 250_000
_QUERY_CACHE_MAX = 192
_QUERY_CACHE_LOCK = threading.Lock()
_QUERY_CACHE: OrderedDict = OrderedDict()
_WORKSPACE_COUNTS_CACHE_MAX = 64
_WORKSPACE_COUNTS_CACHE: OrderedDict = OrderedDict()


def _source_db_fingerprint(index):
    """Fast stat fingerprint of state.db (+ WAL); kept for compatibility."""
    parts_fp = []
    source_path = getattr(index, 'source_path', None)
    if source_path is None:
        source_path = Path(index.home) / 'state.db'
    else:
        source_path = Path(source_path)
    for candidate in (source_path, Path(str(source_path) + '-wal')):
        try:
            st = candidate.stat()
            parts_fp.append((st.st_ino, st.st_mtime_ns, st.st_size))
        except OSError:
            parts_fp.append(None)
    return tuple(parts_fp)


def _config_fingerprint(home):
    """Fast stat fingerprint of config.yaml and projects.db (no state.db-wal churn)."""
    home_path = Path(home)
    stats = []
    for name in ('config.yaml', 'projects.db'):
        try:
            st = (home_path / name).stat()
            stats.append((st.st_ino, st.st_mtime_ns, st.st_size))
        except OSError:
            stats.append(None)
    return tuple(stats)


def _cache_get(store: OrderedDict, key):
    with _QUERY_CACHE_LOCK:
        hit = store.get(key)
        if hit is None:
            return None
        store.move_to_end(key)
        return copy.deepcopy(hit)


def _cache_put(store: OrderedDict, key, value, max_entries: int):
    frozen = copy.deepcopy(value)
    with _QUERY_CACHE_LOCK:
        store[key] = frozen
        store.move_to_end(key)
        while len(store) > max_entries:
            store.popitem(last=False)


def mention(kind, target):
    from agent.context_references import format_reference_value, parse_context_references
    if not isinstance(target, str) or any(ord(c) < 32 for c in target):
        return None
    text = '@' + kind + ':' + format_reference_value(target)
    parsed = parse_context_references(text)
    return text if len(parsed) == 1 and parsed[0].target == target else None


def public_url(value):
    if not isinstance(value, str) or len(value) > 4096 or any(ord(c) <= 32 for c in value):
        return False
    try:
        url = urlsplit(value)
        host = url.hostname
        if url.scheme not in {'http', 'https'} or not host or url.username or url.password:
            return False
        if host.lower() == 'localhost' or host.lower().endswith(('.local', '.localhost')):
            return False
        _ = url.port
        try:
            return ipaddress.ip_address(host).is_global
        except ValueError:
            return not any(c in host for c in '\\<>`\"\'')
    except ValueError:
        return False


def author_fields(profile, message):
    role = message.get('role')
    kind = 'me' if role == 'user' else 'agent' if role in {'assistant', 'tool'} else 'unknown'
    return {'author_kind': kind, 'author_profile': profile if kind == 'agent' else None}


def source_occurrence(profile, session, message, rid):
    mid = str(message.get('message_uid') or message.get('id'))
    observed = message.get('timestamp')
    if type(observed) not in (int, float) or not math.isfinite(observed):
        observed = None
    return {'id': digest([profile, session['id'], mid, rid]), 'stored_session_id': session['id'],
            'message_id': mid, 'observed_at': observed, 'source_chat_title': session.get('title'),
            'action': 'referenced', 'outcome': 'referenced', 'provenance': 'message_link',
            **author_fields(profile, message)}


def link_candidates(content, status):
    for _, text in strings(content, status):
        text = visible(text)
        explicit = re.compile(r'(?<!!)\[([^\]\n]*)\]\((https?://[^\s)]+)\)')
        for match in explicit.finditer(text):
            if public_url(match[2]):
                yield match[2], match[1][:512] or None
        for match in re.finditer(r'https?://[^\s<>\"\[\]`]+', explicit.sub(' ', text)):
            url = match[0].rstrip('.,')
            while url.endswith(')') and url.count(')') > url.count('('):
                url = url[:-1]
            if public_url(url):
                yield url, None


def project_links(profile, session, messages, workspaces, status):
    rows = {}
    cwd = Path(session.get('cwd') or '/')
    workspace_id = next((w['id'] for w in sorted(workspaces, key=lambda w: len(w['root_path']), reverse=True)
                         if cwd.is_relative_to(Path(w['root_path']))), None)
    for message in messages:
        if message.get('role') not in {'user', 'assistant'} or message.get('active', 1) == 0:
            continue
        if message.get('display_kind') in {'reasoning', 'thinking', 'scratchpad'}:
            continue
        for ordinal, (url, title) in enumerate(link_candidates(message.get('content'), status)):
            if ordinal >= MAX_REFERENCES:
                status['links_partial'] = True
                break
            rid = digest(['link-v1', profile, url])
            occurrence = source_occurrence(profile, session, message, rid)
            previous = rows.get(rid)
            history = {o['id']: o for o in previous['occurrences']} if previous else {}
            history[occurrence['id']] = occurrence
            row = {'id': rid, 'profile': profile, 'kind': 'link', 'url': url, 'title': title,
                   'display_name': title or url, 'workspace_id': workspace_id,
                   **{k: v for k, v in occurrence.items() if k != 'id'},
                   'tag': None, 'mention_text': mention('url', url), 'occurrences': list(history.values())[-100:]}
            if delegate_child(session):
                row['subagent'] = True
            row['occurrences_partial'] = len(history) > 100 or bool(previous and previous.get('occurrences_partial'))
            rows[rid] = row
    if status.get('truncated'):
        status['links_partial'] = True
    return list(rows.values())


def attachment_paths(message):
    """Only structured user attachment blocks carry file intent, not arbitrary prose."""
    if message.get('role') != 'user':
        return
    blocks = decode(message.get('content'))
    blocks = blocks[:512] if isinstance(blocks, list) else []
    metadata = decode(message.get('display_metadata'))
    if isinstance(metadata, dict) and isinstance(metadata.get('attachments'), list):
        blocks += [{**block, 'type': block.get('type', 'attachment')} for block in metadata['attachments'][:512]
                   if isinstance(block, dict)]
    for block in blocks:
        if not isinstance(block, dict) or block.get('type') not in {'file', 'input_file', 'image_url', 'input_image', 'attachment'}:
            continue
        value = block.get('file') or block.get('image_url') or block
        if isinstance(value, dict):
            value = value.get('path') or value.get('file_path') or value.get('url') or value.get('image_url')
        if isinstance(value, str):
            yield value


def project_attachments(messages, add, status, *, enabled=True):
    if not enabled:
        return
    for message in messages:
        if message.get('role') != 'user' or message.get('active', 1) == 0 or message.get('display_kind') in {'reasoning', 'thinking', 'scratchpad'}:
            continue
        content = decode(message.get('content'))
        if isinstance(content, list) and len(content) > 512:
            status['attachments_partial'] = True
        if isinstance(content, str) and len(content) > MAX_STRING and content.lstrip().startswith('['):
            status['attachments_partial'] = True
        metadata = decode(message.get('display_metadata'))
        attachments = metadata.get('attachments') if isinstance(metadata, dict) else None
        if isinstance(attachments, list) and len(attachments) > 512:
            status['attachments_partial'] = True
        if isinstance(metadata, str) and len(metadata) > MAX_STRING:
            status['attachments_partial'] = True
        for value in attachment_paths(message):
            add(value, 'referenced', message, 'user_attachment')


def media(display_name, mime):
    return is_image(display_name, mime) or (mime or '').startswith(('audio/', 'video/'))


def _decode_cursor(cursor, scope):
    if cursor is None:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor))
        after = data['after']
        if data['scope'] != scope or len(after) != 3:
            raise ValueError()
        if type(after[0]) is not int or after[0] not in (0, 1) or type(after[1]) not in (int, float):
            raise ValueError()
        if not math.isfinite(after[1]) or not isinstance(after[2], str):
            raise ValueError()
        return after
    except (ValueError, TypeError, KeyError):
        raise HTTPException(409, 'Invalid or stale index cursor') from None


def _admission(db, index, params):
    source = index.home / 'state.db'
    if not source.is_file() or source.is_symlink():
        raise HTTPException(503, 'Session store unavailable')
    db.execute('ATTACH DATABASE ? AS source', (read_only_db_uri(source),))
    columns = {r[1] for r in db.execute('PRAGMA source.table_info(sessions)')}
    clauses = ['e.generation=?', 'e.private=0', "coalesce(json_extract(e.data,'$.subagent'),0)=0"]
    values = []
    for column in ('archived', 'hidden'):
        if column in columns:
            clauses.append('coalesce(s.' + column + ',0)=0')
    sid = params['session_id']
    if sid is not None:
        where = ' AND '.join(c.replace('s.', '') for c in clauses[3:])
        row = db.execute('SELECT id FROM source.sessions WHERE id=?' + (' AND ' + where if where else ''), (sid,)).fetchone()
        if row is None:
            raise HTTPException(400, 'Unknown explicit session')
        lineage = sorted(index._lineage(db, sid))
        clauses.append('e.sid IN (' + ','.join('?' for _ in lineage) + ')')
        values.extend(lineage)
    wid = params['workspace_id']
    if wid is not None:
        if wid not in {w['id'] for w in index.workspaces}:
            raise HTTPException(403, 'Workspace denied')
        clauses.append('e.workspace_id=?')
        values.append(wid)
    if params['q']:
        clauses.append('instr(e.search,?)>0')
        values.append(params['q'].casefold())
    if params['author'] != 'all':
        clauses.append('o.author_kind=?')
        values.append('agent' if params['author'] == 'agents' else 'me')
    clauses.append("o.action NOT IN ('write_failed','pending')")
    if sid is None:
        clauses.append("(e.kind='link' OR o.action IN ('delivered','created','edited') OR o.provenance='user_attachment')")
    return clauses, values


def workspace_children(index, params):
    if not params.get('include_workspace'):
        if params.get('directory_path') is not None:
            raise HTTPException(400, 'Directory requires workspace inclusion')
        return [], None, False
    wid = params['workspace_id']
    workspace = next((w for w in index.workspaces if w['id'] == wid), None)
    if workspace is None:
        raise HTTPException(403, 'Workspace required')
    from plugins.cloudseed_mobile.workspace_files import workspace as browse_workspace
    try:
        root = browse_workspace(index.profile, wid)
    except HTTPException as exc:
        raise HTTPException(403, 'Workspace browsing denied') from exc
    path = params.get('directory_path') or ''
    parts(path)
    fd = open_beneath(root, path, directory=True)
    children = []
    partial = False
    try:
        with os.scandir(fd) as entries:
            for ordinal, entry in enumerate(entries):
                if ordinal >= 200:
                    partial = True
                    break
                relative = str(PurePosixPath(path) / entry.name)
                try:
                    parts(relative)
                except HTTPException:
                    continue
                info = entry.stat(follow_symlinks=False)
                directory = stat.S_ISDIR(info.st_mode)
                if not (directory or stat.S_ISREG(info.st_mode)):
                    continue
                if not directory and not suffix_allowed(workspace, relative):
                    continue
                if params['q'].casefold() not in relative.casefold():
                    continue
                mime = mimetypes.guess_type(relative)[0]
                children.append({'id': digest([index.profile, wid, relative]), 'profile': index.profile,
                                 'kind': 'workspace_directory' if directory else 'file', 'display_name': entry.name,
                                 'relative_path': relative, 'workspace_id': wid, 'stored_session_id': None,
                                 'message_id': None, 'source_chat_title': None, 'observed_at': None,
                                 'byte_size': None if directory else info.st_size, 'display_type': mime,
                                 'author_kind': 'unknown', 'author_profile': None, 'is_directory': directory,
                                 'collection': None, 'mention_text': mention('folder' if directory else 'file', str(root / relative))})
    finally:
        os.close(fd)
    children.sort(key=lambda r: r['id'])
    return children, digest(children), partial


def _materialize(db, clauses, args):
    db.execute('''CREATE TEMP TABLE evidence AS
        SELECT e.sid,e.workspace_id,e.id,e.kind,e.rowid AS entry_rowid,o.value AS occurrence,
               o.sort_null,o.sort_time,o.category,o.oid,o.message_id,o.truncated
        FROM entries e JOIN source.sessions s ON s.id=e.sid JOIN index_occurrences o ON o.sid=e.sid AND o.id=e.id
        WHERE ''' + ' AND '.join(clauses), args)
    db.execute('CREATE INDEX evidence_id ON evidence(id)')
    db.execute('''CREATE TEMP TABLE matched AS WITH ranked AS (
        SELECT *,row_number() OVER (PARTITION BY id ORDER BY sort_null,sort_time,oid) AS rank
        FROM evidence) SELECT * FROM ranked WHERE rank=1''')
    db.execute('CREATE INDEX matched_page ON matched(category,sort_null,sort_time,id)')


def file_mention(index, row):
    if row.get('kind') != 'file':
        return mention('url', row.get('url'))
    workspace = next((w for w in index.workspaces if w['id'] == row.get('workspace_id')), None)
    if workspace is None or not row.get('relative_path'):
        return None
    try:
        fd = open_beneath(workspace['root_path'], row['relative_path'])
    except (OSError, HTTPException):
        return None
    try:
        if row.get('width') is None and is_image(row.get('display_name'), row.get('display_type')):
            dims = probe_fd_dimensions(fd)
            if dims is not None:
                row['width'], row['height'] = dims
    finally:
        os.close(fd)
    return mention('file', str(Path(workspace['root_path']) / row['relative_path']))


def _item(index, raw, occurrence, link):
    row = json.loads(raw)
    source = json.loads(occurrence)
    for key in ('stored_session_id', 'message_id', 'source_chat_title', 'observed_at', 'author_kind', 'author_profile'):
        row[key] = source.get(key)
    row.setdefault('author_kind', 'unknown')
    row['author_kind'] = row['author_kind'] or 'unknown'
    if link:
        keys = ('id', 'profile', 'url', 'title', 'stored_session_id', 'message_id', 'source_chat_title',
                'observed_at', 'workspace_id', 'author_kind', 'author_profile', 'tag', 'mention_text')
        return {k: row.get(k) for k in keys}
    row.update(is_directory=False, collection=None)
    row.pop('artifact_first_seen', None)
    row['mention_text'] = file_mention(index, row)
    row['occurrences'] = [source]
    return row


def workspace_counts(index):
    """Optional folder counts never turn a working workspace browser into an error."""
    counts = {w['id']: None for w in index.workspaces}
    try:
        conn_ctx = index.connection(read_only=True, allow_temp=True)
    except TypeError:
        conn_ctx = index.connection(uri=True)
    try:
        with conn_ctx as db:
            db.execute('BEGIN')
            meta = index.snapshot(db)
            if not (meta.get('generation') and meta.get('source_signature') and meta.get('scan_version') == index.scan_version):
                return counts
            cache_key = (
                str(index.home), index.profile, meta.get('index_revision'), meta.get('generation'),
                meta.get('grant_signature'), digest(index.workspaces), _config_fingerprint(index.home),
                bool(meta.get('refresh_pending')),
            )
            cached = _cache_get(_WORKSPACE_COUNTS_CACHE, cache_key)
            if cached is not None:
                return cached
            params = dict(session_id=None, workspace_id=None, q='', author='all')
            clauses, values = _admission(db, index, params)
            deadline = time.monotonic() + 0.75
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), QUERY_PROGRESS_STEPS)
            _materialize(db, clauses, [meta['generation'], *values])
            rows = list(db.execute('SELECT workspace_id,count(DISTINCT id) FROM evidence GROUP BY workspace_id'))
            counts = {w['id']: 0 for w in index.workspaces}
            for wid, count in rows:
                if wid in counts:
                    counts[wid] = count
            if not meta.get('refresh_pending'):
                _cache_put(_WORKSPACE_COUNTS_CACHE, cache_key, counts, _WORKSPACE_COUNTS_CACHE_MAX)
    except FileNotFoundError:
        return counts
    except sqlite3.DatabaseError as exc:
        msg = str(exc).lower()
        if 'no such table' in msg or 'file is not a database' in msg or 'not a database' in msg:
            return counts
        raise
    return counts


def _snapshot(index, principal, meta):
    from plugins.cloudseed_mobile.deliverables_index import FILES_SCAN_VERSION
    revision = meta.get('index_revision') or digest(['cold', index.profile])
    token = digest([principal, str(index.home), index.profile, revision, meta.get('generation'),
                    digest(index.workspaces), FILES_SCAN_VERSION])
    return revision, token


def _coverage_flags(db, index, params):
    columns = {r[1] for r in db.execute('PRAGMA source.table_info(sessions)')}
    clauses = ['1=1', *('coalesce(s.' + column + ',0)=0' for column in ('archived', 'hidden') if column in columns)]
    values = []
    if params['session_id'] is not None:
        lineage = sorted(index._lineage(db, params['session_id']))
        clauses.append('c.sid IN (' + ','.join('?' for _ in lineage) + ')')
        values.extend(lineage)
    if params['workspace_id'] is not None:
        clauses.append('(c.workspace_id=? OR EXISTS (SELECT 1 FROM entries e WHERE e.sid=c.sid AND e.workspace_id=?))')
        values.extend([params['workspace_id'], params['workspace_id']])
    return db.execute('SELECT coalesce(max(c.files_partial),0),coalesce(max(c.links_partial),0) FROM index_coverage c JOIN source.sessions s ON s.id=c.sid WHERE ' + ' AND '.join(clauses), values).fetchone()


def _totals(db, index, params, meta):
    counts = dict(db.execute('SELECT category,count(*) FROM matched GROUP BY category'))
    messages = db.execute('SELECT count(*) FROM (SELECT DISTINCT sid,message_id FROM evidence)').fetchone()[0]
    truncated = db.execute('SELECT 1 FROM evidence WHERE truncated=1 LIMIT 1').fetchone()
    files_partial, links_partial = _coverage_flags(db, index, params)
    known = bool(meta.get('generation') and meta.get('source_signature') and meta.get('scan_version') == index.scan_version)
    totals = {key: counts.get(key, 0) if known and not files_partial else None for key in ('media', 'files')}
    totals['links'] = counts.get('links', 0) if known and not links_partial else None
    complete = known and not files_partial and not links_partial and not truncated
    totals['messages'] = messages if complete else None
    return totals, complete


def _page_candidates(db, index, params, links, after):
    item_filter = "category='links'" if links else "category!='links'"
    args = []
    if not links and params.get('category', 'all') != 'all':
        item_filter += ' AND category=?'
        args.append(params['category'])
    if after:
        item_filter += ' AND (sort_null,sort_time,id)>(?,?,?)'
        args.extend(after)
    fetched = list(db.execute('SELECT id,sort_null,sort_time,(SELECT data FROM entries WHERE rowid=matched.entry_rowid),occurrence FROM matched WHERE ' + item_filter + ' ORDER BY sort_null,sort_time,id LIMIT ?', [*args, params['limit'] + 1]))
    return [(null, timestamp, rid, _item(index, data, occurrence, links)) for rid, null, timestamp, data, occurrence in fetched]


def _append_children(db, candidates, children, params, after):
    if not children or params['author'] != 'all':
        return
    keys = [row['id'] for row in children]
    present = {r[0] for r in db.execute('SELECT id FROM matched WHERE id IN (' + ','.join('?' for _ in keys) + ')', keys)}
    for row in children:
        category = params.get('category', 'all')
        if category != 'all' and (row['is_directory'] or media(row['display_name'], row.get('display_type')) != (category == 'media')):
            continue
        if row['id'] not in present and (after is None or (1, 0, row['id']) > tuple(after)):
            candidates.append((1, 0, row['id'], row))


def _file_metadata(db, index, items, generation):
    if not items:
        return
    ids = [r['id'] for r in items if r['message_id'] is not None]
    if ids:
        history_sql = "SELECT id,occurrence FROM (SELECT id,occurrence,row_number() OVER (PARTITION BY id ORDER BY sort_null,sort_time) AS ordinal FROM evidence WHERE id IN (" + ','.join('?' for _ in ids) + ')) WHERE ordinal<=101'
        histories = {}
        for rid, occurrence in db.execute(history_sql, ids):
            histories.setdefault(rid, []).append(json.loads(occurrence))
        for row in items:
            if row['id'] in histories:
                row['occurrences'] = histories[row['id']][:100]
                row['occurrences_partial'] = bool(row.get('occurrences_partial')) or len(histories[row['id']]) > 100
    artifacts = index._artifacts(db, generation, [r.get('artifact_key') for r in items])
    for row in items:
        versions = artifacts.get(row.get('artifact_key'))
        if versions:
            row['version_count'] = len(versions)
            row['version_index'] = next((v['index'] for v in versions if v['version_hash'] == row.get('version_hash')), None)


def _backfill_page_image_dimensions(index, items):
    roots = {w['id']: w['root_path'] for w in index.workspaces}
    for row in items:
        if (row.get('kind') != 'file' or row.get('is_directory') or row.get('width') is not None
                or not is_image(row.get('display_name'), row.get('display_type'))):
            continue
        root = roots.get(row.get('workspace_id'))
        rel = row.get('relative_path')
        if not root or not isinstance(rel, str) or not rel:
            continue
        try:
            fd = open_beneath(root, rel)
        except (OSError, HTTPException):
            continue
        try:
            dims = probe_fd_dimensions(fd)
        finally:
            os.close(fd)
        if dims is not None:
            row['width'], row['height'] = dims


def _cold_query_index(index, principal, params, links, children, directory_revision, directory_partial):
    meta = index.snapshot()
    revision, snapshot = _snapshot(index, principal, meta)
    if params['snapshot_id'] is not None and params['snapshot_id'] != snapshot:
        raise HTTPException(409, 'Stale index snapshot')
    source = index.home / 'state.db'
    if not source.is_file() or source.is_symlink():
        raise HTTPException(503, 'Session store unavailable')
    sid = params['session_id']
    if sid is not None:
        sconn = sqlite3.connect(read_only_db_uri(source), uri=True, timeout=0.25)
        try:
            columns = {r[1] for r in sconn.execute('PRAGMA table_info(sessions)')}
            clauses = ['coalesce(' + col + ',0)=0' for col in ('archived', 'hidden') if col in columns]
            where = (' AND ' + ' AND '.join(clauses)) if clauses else ''
            if sconn.execute('SELECT id FROM sessions WHERE id=?' + where, (sid,)).fetchone() is None:
                raise HTTPException(400, 'Unknown explicit session')
        finally:
            sconn.close()
    wid = params['workspace_id']
    if wid is not None and wid not in {w['id'] for w in index.workspaces}:
        raise HTTPException(403, 'Workspace denied')
    scope = digest([principal, snapshot, links, params['session_id'], params['workspace_id'], params['q'],
                    params['author'], params.get('category'), params.get('include_workspace'),
                    params.get('directory_path'), directory_revision])
    after = _decode_cursor(params['cursor'], scope)
    candidates = []
    if not links and children and params['author'] == 'all':
        category = params.get('category', 'all')
        for row in children:
            if category != 'all' and (row['is_directory'] or media(row['display_name'], row.get('display_type')) != (category == 'media')):
                continue
            if after is None or (1, 0, row['id']) > tuple(after):
                candidates.append((1, 0, row['id'], row))
    candidates.sort(key=lambda r: r[:3])
    page = candidates[:params['limit']]
    items = [r[3] for r in page]
    if not links:
        _backfill_page_image_dimensions(index, items)
    cursor = base64.urlsafe_b64encode(json.dumps({'scope': scope, 'after': page[-1][:3]}).encode()).decode() if len(candidates) > len(page) and page else None
    totals = {'media': None, 'files': None, 'links': None, 'messages': None}
    return {'schema_version': 1, 'profile': index.profile, 'snapshot_id': snapshot, 'index_revision': revision,
              'items': items, 'next_cursor': cursor, 'totals': totals,
              'coverage': {'complete': False, 'refresh_pending': meta['refresh_pending'], 'updated_at': meta.get('updated_at')}}


def query_index(index, principal, params, *, links=False):
    children, directory_revision, directory_partial = workspace_children(index, params)
    try:
        with index.connection(read_only=True, allow_temp=True) as db:
            db.execute('BEGIN')
            meta = index.snapshot(db)
            revision, snapshot = _snapshot(index, principal, meta)
            if params['snapshot_id'] is not None and params['snapshot_id'] != snapshot:
                raise HTTPException(409, 'Stale index snapshot')
            clauses, values = _admission(db, index, params)
            scope = digest([principal, snapshot, links, params['session_id'], params['workspace_id'], params['q'],
                            params['author'], params.get('category'), params.get('include_workspace'),
                            params.get('directory_path'), directory_revision])
            after = _decode_cursor(params['cursor'], scope)
            deadline = time.monotonic() + 0.75
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), QUERY_PROGRESS_STEPS)
            cache_key = (
                scope,
                params['cursor'],
                params['limit'],
                bool(directory_partial),
                bool(meta['refresh_pending']),
                meta.get('index_revision'),
                meta.get('grant_signature'),
                _config_fingerprint(index.home),
            )
            cached = _cache_get(_QUERY_CACHE, cache_key)
            if cached is not None:
                return cached
            args = [meta.get('generation'), *values]
            _materialize(db, clauses, args)
            totals, complete = _totals(db, index, params, meta)
            candidates = _page_candidates(db, index, params, links, after)
            if not links:
                _append_children(db, candidates, children, params, after)
            candidates.sort(key=lambda r: r[:3])
            page = candidates[:params['limit']]
            items = [r[3] for r in page]
            if not links:
                _file_metadata(db, index, items, meta.get('generation'))
                _backfill_page_image_dimensions(index, items)
            cursor = base64.urlsafe_b64encode(json.dumps({'scope': scope, 'after': page[-1][:3]}).encode()).decode() if len(candidates) > len(page) and page else None

            result = {'schema_version': 1, 'profile': index.profile, 'snapshot_id': snapshot, 'index_revision': revision,
                      'items': items, 'next_cursor': cursor, 'totals': totals,
                      'coverage': {'complete': complete and not directory_partial, 'refresh_pending': meta['refresh_pending'], 'updated_at': meta.get('updated_at')}}
            if not meta.get('refresh_pending'):
                _cache_put(_QUERY_CACHE, cache_key, result, _QUERY_CACHE_MAX)
            return result
    except FileNotFoundError:
        return _cold_query_index(index, principal, params, links, children, directory_revision, directory_partial)
    except sqlite3.DatabaseError as exc:
        msg = str(exc).lower()
        if 'no such table' in msg or 'file is not a database' in msg or 'not a database' in msg:
            return _cold_query_index(index, principal, params, links, children, directory_revision, directory_partial)
        raise
