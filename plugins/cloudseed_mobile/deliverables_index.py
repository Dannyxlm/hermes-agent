"""Per-profile rebuildable cache; GET reads cache, bounded background work reads DB.

A workspace grant fence invalidates access immediately. Source changes schedule a
new scan while completed session projections stay readable. Message/session
keysets checkpoint bounded work; a session replacement is published atomically.
"""
import base64
import contextlib
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time
from urllib.parse import urlsplit

from fastapi import HTTPException
from sqlite_support import read_only_db_uri
from plugins.cloudseed_mobile import session_baseline
from plugins.cloudseed_mobile.deliverables import delegate_child, earliest, project, decode, MAX_STRING, is_image
from plugins.cloudseed_mobile.image_probe import probe_fd_dimensions
from plugins.cloudseed_mobile.links_index import mention_target
from plugins.cloudseed_mobile.workspace_files import digest, open_beneath, parts

LOG=logging.getLogger(__name__)

MAX_MESSAGES=2000
MAX_SEGMENT_BYTES=4*1024*1024
REFRESH_SECONDS=0.75
# Files › Recent lists only files that exist now. Path text cut out of tool output or
# code (`+str(generation`, `example.pdf'`) never reaches it. Each page may examine this
# many candidates per requested row before handing back a cursor.
RECENT_SCAN_FACTOR=4
MAX_PUBLICATION_ROWS=2000
SCAN_VERSION=8
FILES_SCAN_VERSION=11
# Desktop keeps at most this many versions of one artifact; the versions route matches.
MAX_ARTIFACT_VERSIONS=20
MAX_LINEAGE_HOPS=64
# Every session is read again at least this often, a few per refresh and never as a new scan epoch,
# in case the source changed in a way its own counters do not show.
REVERIFY_SECONDS=24*3600
_LOCKS={}
_LOCK_GUARD=threading.Lock()


def source_signature(home, *, ignore_empty_wal=False):
    values=[]
    for name in ('state.db','state.db-wal'):
        path=home/name
        try:
            st=path.stat()
            values.append((name,None) if ignore_empty_wal and name.endswith('-wal') and st.st_size<=32 else (name,st.st_ino,st.st_size,st.st_mtime_ns))
        except FileNotFoundError: values.append((name,None))
    return digest(values)


CREATED_MEDIA_EXTS=frozenset('pdf svg docx xlsx pptx mp4 mov webm mp3 wav m4a'.split())
# Documents a tool's own report or the assistant's prose said were made. A raw
# write_file of HTML/Markdown in a repository is source work, not a deliverable.
CUED_DOCUMENT_EXTS=frozenset('html htm md csv'.split())
CUED_PROVENANCE=('tool_path:','assistant_path','producer:','tool_artifact')


def created_artifact(row):
    """A made image, PDF, office or media file is a deliverable wherever it was saved
    (`accounts/x/artifacts/screenshots/a.png`, `ops/y/qa/b.png`), not only under outputs/."""
    if row.get('kind')!='file' or row.get('action')!='created': return False
    if is_image(row.get('display_name'),row.get('display_type')): return True
    extension=Path(row.get('display_name') or '').suffix.lower().lstrip('.')
    return extension in CREATED_MEDIA_EXTS or (extension in CUED_DOCUMENT_EXTS and str(row.get('provenance') or '').startswith(CUED_PROVENANCE))


def superseded(row,versions,q):
    """Files › Recent shows one row per artifact: its newest version that the same
    Recent filters would list. Older versions stay queryable by id and by chat."""
    if not versions: return False
    query=q.casefold()
    listed=[(v['index'],r['first'],r['id']) for v in versions for r in v['rows'] if r['recent'] and query in r['search']]
    return bool(listed) and max(listed)[2]!=row['id']


def query_cursor(cursor,generation,scope):
    """Validate the opaque page key against the same profile, filters and revision."""
    if not cursor: return None
    if not generation or len(cursor)>8192:
        raise HTTPException(409,'Invalid or stale cursor')
    try:
        data=json.loads(base64.urlsafe_b64decode(cursor))
        if data['scope']!=scope: raise ValueError()
        after=tuple(data['after'])
        if len(after)!=2 or not isinstance(after[0],(int,float)) or not isinstance(after[1],str): raise ValueError()
    except (ValueError,KeyError,TypeError): raise HTTPException(409,'Invalid or stale cursor') from None
    return after


class DeliverablesIndex:
    def __init__(self,home,profile,workspaces,*,files_index=False):
        self.home=Path(home); self.profile=profile; self.workspaces=workspaces
        self.files_index=files_index
        self.scan_version=FILES_SCAN_VERSION if files_index else SCAN_VERSION
        self.path=self.home/'plugin_data/cloudseed_mobile'/('files-index.sqlite3' if files_index else 'deliverables.sqlite3')
        with _LOCK_GUARD:
            self.lock=_LOCKS.setdefault(str(self.path),threading.Lock())

    @contextlib.contextmanager
    def connection(self, *, uri=False, read_only=False, allow_temp=False):
        if read_only:
            if self.path.is_symlink() or not self.path.is_file():
                raise FileNotFoundError(str(self.path))
            db=sqlite3.connect(read_only_db_uri(self.path),timeout=1,uri=True)
            try:
                if not allow_temp:
                    db.execute('PRAGMA query_only=1')
                yield db
            finally:
                db.close()
            return
        self.path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        db=sqlite3.connect(self.path,timeout=1,uri=uri)
        try:
            if self.files_index: db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE IF NOT EXISTS segments(sid TEXT PRIMARY KEY,fingerprint TEXT,data TEXT);
                CREATE TABLE IF NOT EXISTS session_nodes(sid TEXT PRIMARY KEY,
                    parent_id TEXT,compression INTEGER NOT NULL DEFAULT 0,scan_epoch INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS session_nodes_parent ON session_nodes(parent_id);
                CREATE INDEX IF NOT EXISTS session_nodes_scan ON session_nodes(scan_epoch,sid);
                CREATE TABLE IF NOT EXISTS entries(
                    sid TEXT, id TEXT, generation TEXT, sort_time REAL,
                    workspace_id TEXT, kind TEXT, private INTEGER, recent INTEGER,
                    search TEXT, data TEXT, inline_content TEXT,
                    PRIMARY KEY(sid,id));
                CREATE INDEX IF NOT EXISTS entries_page ON entries(generation,sort_time,id);
                CREATE INDEX IF NOT EXISTS entries_gen_id_kind ON entries(generation,id,kind);
                CREATE INDEX IF NOT EXISTS entries_artifact ON entries(generation,json_extract(data,'$.artifact_key'))
                    WHERE kind='inline_content';
                CREATE TABLE IF NOT EXISTS staged(sid TEXT,id TEXT,data TEXT,inline_content TEXT,
                    PRIMARY KEY(sid,id));
                CREATE TABLE IF NOT EXISTS publication(sid TEXT PRIMARY KEY,after_id TEXT,fingerprint TEXT);
                CREATE TABLE IF NOT EXISTS index_coverage(
                    sid TEXT PRIMARY KEY,workspace_id TEXT,files_partial INTEGER,links_partial INTEGER);
                CREATE TABLE IF NOT EXISTS index_occurrences(
                    sid TEXT,id TEXT,ordinal INTEGER,value TEXT,author_kind TEXT,category TEXT,
                    sort_null INTEGER,sort_time REAL,oid TEXT,message_id TEXT,action TEXT,provenance TEXT,
                    truncated INTEGER,PRIMARY KEY(sid,id,ordinal));
                CREATE INDEX IF NOT EXISTS index_occurrences_cat_sort
                    ON index_occurrences(category,sort_null,sort_time,sid,id);
                CREATE TABLE IF NOT EXISTS prepared_occurrences AS SELECT * FROM index_occurrences WHERE 0;
                CREATE UNIQUE INDEX IF NOT EXISTS prepared_occurrences_key ON prepared_occurrences(sid,id,ordinal);
            ''' + session_baseline.BASELINE_TABLE_SQL + '''
                CREATE TABLE IF NOT EXISTS prepared_entries(
                    sid TEXT,id TEXT,generation TEXT,sort_time REAL,workspace_id TEXT,kind TEXT,
                    private INTEGER,recent INTEGER,search TEXT,data TEXT,inline_content TEXT,
                    PRIMARY KEY(sid,id));
            ''')
            # Keep segments' three-column contract: the deployed runtime uses
            # positional INSERTs when a release is rolled back onto this cache.
            yield db
            db.commit()
        finally: db.close()

    def _meta(self,db):
        return {k:json.loads(v) for k,v in db.execute("SELECT key,value FROM meta WHERE key!='lineage'")}

    @staticmethod
    def visible_sessions(db, *, attached=False):
        """Fingerprint live joins, even between publication checkpoints.

        The published revision covers outputs but cannot attest to an archive,
        hide or deletion in state.db. Read exactly the source predicate used
        for Files and Links within the same transaction as their evidence.
        """
        schema = 'source' if attached else 'main'
        columns = {r[1] for r in db.execute(f'PRAGMA {schema}.table_info(sessions)')}
        filters = [f'coalesce(s.{col},0)=0' for col in ('archived', 'hidden') if col in columns]
        where = ' AND '.join(filters) or '1'
        if attached:
            # Bind the publication to withdrawals of indexed sessions that carry
            # entries or partial flags. Empty cron runs cannot churn snapshot_id
            # or bust cross-profile caches.
            sql = f'''SELECT json_group_array(sid) FROM (
                          SELECT c.sid FROM (
                              SELECT sid FROM index_coverage WHERE files_partial!=0 OR links_partial!=0
                              UNION
                              SELECT DISTINCT sid FROM entries
                          ) c
                          LEFT JOIN source.sessions s ON s.id=c.sid
                          WHERE s.id IS NULL OR NOT ({where})
                          ORDER BY c.sid
                      )'''
        else:
            # The cross-profile lookup has just the source DB. A newly
            # inserted session may cost a miss but never a stale snapshot.
            sql = f'SELECT json_group_array(s.id) FROM sessions s WHERE {where}'
        ids = db.execute(sql).fetchone()[0]
        return filters, hashlib.sha256(ids.encode()).hexdigest()

    def _save(self,db,meta,previous):
        db.executemany('DELETE FROM meta WHERE key=?',[(k,) for k in previous.keys()-meta.keys()])
        db.executemany('INSERT OR REPLACE INTO meta VALUES(?,?)',
                       [(k,json.dumps(v)) for k,v in meta.items() if k not in previous or previous[k]!=v])

    def _remember_session(self,cache,session,epoch):
        sid=session['id']; parent=None if self.files_index and delegate_child(session) else session.get('parent_session_id'); compression=session.get('end_reason')=='compression'
        old=cache.execute('SELECT parent_id,compression FROM session_nodes WHERE sid=?',(sid,)).fetchone()
        cache.execute('''INSERT INTO session_nodes(sid,parent_id,compression,scan_epoch) VALUES(?,?,?,?)
                         ON CONFLICT(sid) DO UPDATE SET parent_id=excluded.parent_id,
                         compression=excluded.compression,scan_epoch=excluded.scan_epoch''',
                      (sid,parent,int(compression),epoch))
        return old is not None and old!=(parent,int(compression))

    def _lineage(self,cache,sid):
        # Both directions are indexed; UNION also terminates malformed cycles.
        return {r[0] for r in cache.execute('''WITH RECURSIVE lineage(sid) AS (
            SELECT ?
            UNION
            SELECT parent.sid FROM lineage
                JOIN session_nodes child ON child.sid=lineage.sid
                JOIN session_nodes parent ON parent.sid=child.parent_id AND parent.compression=1
            UNION
            SELECT child.sid FROM lineage
                JOIN session_nodes parent ON parent.sid=lineage.sid AND parent.compression=1
                JOIN session_nodes child ON child.parent_id=parent.sid
        ) SELECT sid FROM lineage''',(sid,))}

    @staticmethod
    def _descendants(cache, sid):
        return [r[0] for r in cache.execute('''WITH RECURSIVE below(sid) AS (
            SELECT sid FROM session_nodes WHERE parent_id=?
            UNION SELECT child.sid FROM below JOIN session_nodes child ON child.parent_id=below.sid
        ) SELECT sid FROM below WHERE sid!=?''', (sid, sid))]

    def _lineage_root(self,source,columns,session,nodes):
        """Oldest compression ancestor, read from the source so scan order cannot change
        it. A delegate child is its own root: its parent's compression is not its own."""
        if not {'parent_session_id','end_reason'}<=columns: return session['id']
        selection=','.join(c for c in ('parent_session_id','end_reason','source') if c in columns)
        if 'model_config' in columns: selection+=",instr(coalesce(model_config,''),'\"_delegate_from\"')>0 AS delegate_child"
        node=session; sid=session['id']; seen={sid}
        while not delegate_child(node) and node.get('parent_session_id') and len(seen)<=MAX_LINEAGE_HOPS:
            parent=node['parent_session_id']
            if parent in seen: break
            if parent not in nodes:
                row=source.execute('SELECT '+selection+' FROM sessions WHERE id=?',(parent,)).fetchone()
                nodes[parent]=dict(row) if row else None
            if not nodes[parent] or nodes[parent].get('end_reason')!='compression': break
            node=nodes[parent]; sid=parent; seen.add(sid)
        return sid

    def _reconcile_session(self,cache,source,selection,sid,meta):
        current=source.execute('SELECT '+selection+' FROM sessions WHERE id=?',(sid,)).fetchone()
        if current:
            # A concurrent insert/rowid move above the keyset will be projected
            # by the next source-signature scan.
            changed=self._remember_session(cache,dict(current),meta['scan_epoch'])
        else:
            had_entries = cache.execute('SELECT 1 FROM entries WHERE sid=? LIMIT 1', (sid,)).fetchone() is not None
            cov = cache.execute('SELECT files_partial,links_partial FROM index_coverage WHERE sid=?', (sid,)).fetchone()
            had_partial = bool(cov and (cov[0] or cov[1]))
            cache.execute('DELETE FROM entries WHERE sid=?',(sid,))
            cache.execute('DELETE FROM segments WHERE sid=?',(sid,))
            cache.execute('DELETE FROM session_nodes WHERE sid=?',(sid,))
            cache.execute('DELETE FROM index_coverage WHERE sid=?',(sid,))
            cache.execute('DELETE FROM index_occurrences WHERE sid=?',(sid,))
            session_baseline.forget(cache,[sid])
            changed = had_entries or had_partial
        if changed: meta['index_revision']=digest([meta.get('index_revision'),sid,time.time_ns()])
        meta['scan_cleanup']=meta.get('scan_cleanup',0)+1

    def _stage(self,cache,sid,rows):
        if rows:
            # New messages may arrive between publication checkpoints.
            cache.execute('DELETE FROM publication WHERE sid=?',(sid,))
            cache.execute('DELETE FROM prepared_entries WHERE sid=?',(sid,))
            cache.execute('DELETE FROM prepared_occurrences WHERE sid=?',(sid,))
        for row in rows:
            inline=row.pop('inline_content',None)
            old=cache.execute('SELECT data,inline_content FROM staged WHERE sid=? AND id=?',(sid,row['id'])).fetchone()
            if old:
                previous=json.loads(old[0])
                history={o['id']:o for o in previous['occurrences']}
                history.update({o['id']:o for o in row['occurrences']})
                rank=lambda r:(r['action'] in {'delivered','created','edited'},r.get('observed_at') is not None,r.get('observed_at') or 0)
                first=earliest(previous,row)
                if rank(previous)>rank(row): row,inline=previous,old[1]
                if first: row['artifact_first_seen']=first
                row['occurrences']=list(history.values())[-100:]
                row['occurrences_partial']=previous.get('occurrences_partial',False) or len(history)>100
            cache.execute('INSERT OR REPLACE INTO staged VALUES(?,?,?,?)',(sid,row['id'],json.dumps(row),inline))

    def _publish(self,cache,sid,generation,deadline,cancel):
        """Checkpoint Python decoding/hashing; only the final SQL swap is atomic."""
        state=cache.execute('SELECT after_id,fingerprint FROM publication WHERE sid=?',(sid,)).fetchone()
        after,revision=state or (None,hashlib.sha256(generation.encode()).hexdigest())
        stopped=lambda: time.monotonic()>deadline or bool(cancel and cancel.is_set())
        clause='' if after is None else ' AND id>?'
        args=(sid,) if after is None else (sid,after)
        rows=cache.execute('SELECT id,data,inline_content FROM staged WHERE sid=?'+clause+' ORDER BY id LIMIT ?',(*args,MAX_PUBLICATION_ROWS))
        for rid,data,inline in rows:
            if stopped(): break
            row=json.loads(data)
            self._prepare_occurrences(cache,sid,row)
            generated_image=row.get('generated') and row.get('provenance','').startswith('producer:') and is_image(row.get('display_name'),row.get('display_type'))
            output_path=(row.get('relative_path') or '').startswith(('outputs/','docs/plans/','docs/reports/','evidence/summaries/'))
            recent=(not row.get('subagent',False) and row.get('availability')!='deleted'
                    and row['action'] in {'delivered','created','edited'}
                    and (row['action']=='delivered' or row['kind']!='file' or generated_image or output_path
                         or created_artifact(row)))
            search=' '.join(str(row.get(k) or '') for k in ('display_name','relative_path','source_chat_title','url','title')).casefold()
            search+=' '+next((w['name'] for w in self.workspaces if w['id']==row.get('workspace_id')),'').casefold()
            cache.execute('INSERT OR REPLACE INTO prepared_entries VALUES(?,?,?,?,?,?,?,?,?,?,?)',(sid,rid,generation,-(row.get('observed_at') or 0),row.get('workspace_id'),row['kind'],int(row.get('private',False)),int(recent),search,data,inline))
            fingerprint=hashlib.sha256(revision.encode())
            fingerprint.update(data.encode()); fingerprint.update((inline or '').encode())
            revision=fingerprint.hexdigest(); after=rid
        cache.execute('INSERT OR REPLACE INTO publication VALUES(?,?,?)',(sid,after,revision))
        if stopped() or cache.execute('SELECT 1 FROM staged WHERE sid=? AND (? IS NULL OR id>?) LIMIT 1',(sid,after,after)).fetchone():
            return None
        had_entries=cache.execute('SELECT 1 FROM entries WHERE sid=? LIMIT 1',(sid,)).fetchone() is not None
        has_prepared=cache.execute('SELECT 1 FROM prepared_entries WHERE sid=? LIMIT 1',(sid,)).fetchone() is not None
        old=cache.execute('SELECT fingerprint FROM segments WHERE sid=?',(sid,)).fetchone()
        changed=not old or old[0]!=revision
        if changed:
            # No JSON/inline-body materialization or Python loop under the final
            # swap. Readers see the previous complete projection until commit.
            cache.execute('DELETE FROM entries WHERE sid=?',(sid,))
            cache.execute('INSERT INTO entries SELECT * FROM prepared_entries WHERE sid=?',(sid,))
            cache.execute('DELETE FROM index_occurrences WHERE sid=?',(sid,))
            cache.execute('INSERT INTO index_occurrences SELECT * FROM prepared_occurrences WHERE sid=?',(sid,))
            cache.execute('INSERT OR REPLACE INTO segments VALUES(?,?,?)',(sid,revision,'[]'))
        cache.execute('DELETE FROM staged WHERE sid=?',(sid,))
        cache.execute('DELETE FROM publication WHERE sid=?',(sid,))
        cache.execute('DELETE FROM prepared_entries WHERE sid=?',(sid,))
        cache.execute('DELETE FROM prepared_occurrences WHERE sid=?',(sid,))
        # A newly scanned session with zero entries leaves published state unchanged.
        return changed and (had_entries or has_prepared)

    def _prepare_occurrences(self,cache,sid,row):
        if not self.files_index: return
        from plugins.cloudseed_mobile.links_index import media
        category='links' if row['kind']=='link' else 'media' if media(row.get('display_name'),row.get('display_type')) else 'files'
        cache.execute('DELETE FROM prepared_occurrences WHERE sid=? AND id=?',(sid,row['id']))
        values=[]
        for ordinal,occurrence in enumerate(row['occurrences']):
            observed=occurrence.get('observed_at')
            values.append((sid,row['id'],ordinal,json.dumps(occurrence),occurrence.get('author_kind','unknown'),category,
                           int(observed is None),-(observed or 0),occurrence['id'],occurrence['message_id'],
                           occurrence['action'],occurrence.get('provenance'),int(row.get('occurrences_partial',False))))
        cache.executemany('INSERT INTO prepared_occurrences VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',values)

    def _messages(self,source,columns,sid,after,*,deadline=None,cancel=None):
        available=[c for c in ('id','session_id','role','tool_call_id','tool_name','timestamp','active','message_uid','display_kind') if c in columns]
        available += [f'substr({c},1,{MAX_STRING+1}) AS {c}' for c in ('content','tool_calls','display_metadata') if c in columns]
        selection=','.join(available)
        messages=[]; size=0; has_more=False
        # One oversized message still advances the keyset. It cannot hide all later messages.
        for row in source.execute('SELECT '+selection+' FROM messages WHERE session_id=? AND id>? ORDER BY id LIMIT ?', (sid,after,MAX_MESSAGES+1)):
            if len(messages)>=MAX_MESSAGES:
                has_more=True; break
            if messages and ((deadline is not None and time.monotonic()>deadline) or (cancel and cancel.is_set())):
                has_more=True; break
            msg=dict(row)
            message_size=sum(len(v) for v in msg.values() if isinstance(v,str))
            if messages and size+message_size>MAX_SEGMENT_BYTES:
                has_more=True; break
            messages.append(msg); size+=message_size
        if not messages: return [],after,False
        last=messages[-1]['id']
        # A call/result pair may straddle a work unit; resolve its outcome from the
        # same read snapshot instead of publishing an incorrect pending mutation.
        result_ids={m.get('tool_call_id') for m in messages if m.get('role')=='tool'}
        calls=set()
        for msg in messages:
            raw=decode(msg.get('tool_calls') or [])
            if isinstance(raw,list):
                calls.update(c['id'] for c in raw if isinstance(c,dict) and isinstance(c.get('id'),str))
        missing=sorted(calls-result_ids)
        for offset in range(0,len(missing),500):
            batch=missing[offset:offset+500]
            rows=source.execute('SELECT '+selection+' FROM messages WHERE session_id=? AND tool_call_id IN ('+','.join('?' for _ in batch)+') AND role=? ORDER BY id',(sid,*batch,'tool'))
            messages.extend(dict(row) for row in rows)
        return messages,last,has_more

    def _project_segment(self,session,messages,root,status):
        rows=project(self.profile,{**session,'lineage_root':root},messages,self.workspaces,
                     status=status,reference_limit=None,index_evidence=self.files_index)
        if self.files_index:
            from plugins.cloudseed_mobile.links_index import project_links
            link_status={}
            rows.extend(project_links(self.profile,session,messages,self.workspaces,link_status))
            status['links_partial']=link_status.get('links_partial',False)
        return rows

    def _stage_coverage(self,meta,status):
        coverage=meta.setdefault('scan_coverage',{})
        coverage['files_partial']=coverage.get('files_partial',False) or status.get('partial',False) or status.get('attachments_partial',False)
        coverage['links_partial']=coverage.get('links_partial',False) or status.get('partial',False) or status.get('links_partial',False)

    def _publish_coverage(self,cache,session,meta):
        if not self.files_index: return False
        cwd=Path(session.get('cwd') or '/')
        workspace=next((w['id'] for w in sorted(self.workspaces,key=lambda w:len(w['root_path']),reverse=True)
                        if cwd.is_relative_to(Path(w['root_path']))),None)
        coverage={} if delegate_child(session) else meta.get('scan_coverage',{})
        values=(workspace,int(coverage.get('files_partial',False)),int(coverage.get('links_partial',False)))
        old=cache.execute('SELECT workspace_id,files_partial,links_partial FROM index_coverage WHERE sid=?',(session['id'],)).fetchone()
        cache.execute('INSERT OR REPLACE INTO index_coverage VALUES(?,?,?,?)',(session['id'],*values))
        if old is None:
            # A newly discovered session with no partial flags cannot change totals or completeness.
            return bool(values[1] or values[2])
        return old!=values

    def _grant_signature(self) -> str:
        """Hash only grant-relevant workspace fields; ignore volatile UI quick_folders."""
        return digest([{k: v for k, v in w.items() if k != 'quick_folders'} for w in self.workspaces])

    def _grants_current(self,meta) -> bool:
        """Also true for the digest written before ``quick_folders`` left it: the same grants."""
        return meta.get('grant_signature') in (self._grant_signature(),digest(self.workspaces))

    def _adopt_legacy_grant(self,cache,meta):
        """Rename the older digest in place. Treating it as a grant change would hide every published
        row behind a new generation and rebuild the index on the first use after a deploy."""
        signature=self._grant_signature()
        if self._grants_current(meta) and meta['grant_signature']!=signature:
            meta['grant_signature']=signature
            cache.execute('INSERT OR REPLACE INTO meta VALUES(?,?)',('grant_signature',json.dumps(signature)))

    def _reset_meta(self,meta,grant_signature,generation,epoch):
        updated={'scan_version':self.scan_version,'grant_signature':grant_signature,
                 'generation':generation or digest([grant_signature,2]),'scan_epoch':epoch}
        if self.files_index and generation:
            updated['index_revision']=meta.get('index_revision')
        return updated

    def _mark(self,source,sid):
        return session_baseline.fingerprint(source,sid) if self.files_index else None

    def _remember_mark(self,cache,sid,mark):
        if self.files_index: session_baseline.remember(cache,sid,mark)

    def _finish_scan(self,meta):
        meta['source_signature']=meta.pop('scan_signature')
        meta.pop('scan_delta',None)
        meta.pop('delta_pending',None)
        if 'scan_start_max_msg_id' in meta:
            meta['last_message_id']=meta.pop('scan_start_max_msg_id')
        if 'scan_start_max_sess_rowid' in meta:
            meta['last_session_rowid']=meta.pop('scan_start_max_sess_rowid')
        if not meta.get('index_revision'):
            meta['index_revision']=digest([meta['generation'],'published'])
        # A runtime that resets the index drops this key, so its baselines are never trusted.
        meta['baseline_generation']=meta['generation']

    @staticmethod
    def _session_select_columns(source):
        session_columns={r[1] for r in source.execute('PRAGMA table_info(sessions)')}
        selected_columns=['rowid AS scan_rowid']+[c for c in ('id','cwd','source','parent_session_id','end_reason','archived','hidden','git_metadata_generation','rewind_count') if c in session_columns]
        if 'title' in session_columns: selected_columns.append('substr(title,1,512) AS title')
        if 'model_config' in session_columns:
            selected_columns.append("instr(coalesce(model_config,''),'\"_delegate_from\"')>0 AS delegate_child")
        return session_columns, ','.join(selected_columns)

    @staticmethod
    def _high_water_marks(source):
        max_sess_rowid = source.execute('SELECT COALESCE(MAX(rowid), 0) FROM sessions').fetchone()[0]
        try:
            max_msg_id = source.execute('SELECT COALESCE(MAX(id), 0) FROM messages').fetchone()[0]
        except sqlite3.OperationalError:
            max_msg_id = 0
        return int(max_msg_id or 0), int(max_sess_rowid or 0)

    def _seed_cursors_if_current(self, cache, meta, previous):
        """Seed delta cursors without rescanning when source_signature already matches."""
        if not self.files_index or ('last_message_id' in meta and 'last_session_rowid' in meta):
            return
        from hermes_cli.sqlite_safe_read import connect_tracked
        state_path = self.home / 'state.db'
        if not state_path.is_file() or state_path.is_symlink():
            return
        source = None
        try:
            source = connect_tracked(read_only_db_uri(state_path), tracking_path=state_path, uri=True, timeout=1.0)
            meta['last_message_id'], meta['last_session_rowid'] = self._high_water_marks(source)
            self._save(cache, meta, previous)
        except sqlite3.Error:
            return
        finally:
            if source is not None:
                source.close()

    def _try_incremental_refresh(self, cache, source, meta, signature, budget, deadline, hard_deadline, cancel) -> bool:
        """Bring a converged ``files_index`` up to date without a new scan epoch, by reading again
        exactly the sessions that differ from what was indexed (``session_baseline``).

        ``source_signature`` moves only once no difference is left, so a write that touched nothing
        indexed settles at once and an edit next to an append is never taken for the append alone.
        False: only an epoch can reconcile (no baseline yet, or a source that can hide an edit)."""
        if (not self.files_index or 'scan_signature' in meta or meta.get('scan_handoff')
                or meta.get('baseline_generation') != meta['generation']):
            return False
        current = session_baseline.read_source_state(source)
        if not current.provable:
            return False
        baseline = session_baseline.load(cache)
        max_msg_id, max_sess_rowid = self._high_water_marks(source)
        session_columns, selection = self._session_select_columns(source)
        msg_columns = {r[1] for r in source.execute('PRAGMA table_info(messages)')}
        gone = baseline.keys() - current.sessions.keys()
        for sid in gone:
            self._reconcile_session(cache, source, selection, sid, meta)
        dirty = current.changed(baseline)
        progress = {'scanned': 0, 'changed': False}

        def scan(sids, first_deadline):
            return self._process_recent_targets(
                cache, source, selection, session_columns, msg_columns, [(sid, 0) for sid in sids], meta, {}, set(),
                budget=budget, deadline=deadline, hard_deadline=first_deadline, cancel=cancel, cursor_key=None,
                progress=progress)

        try:
            stopped_early = scan(dirty[:budget], hard_deadline)
        except sqlite3.OperationalError:
            in_time = time.monotonic() <= (deadline if progress['scanned'] else hard_deadline)
            if in_time or (cancel and cancel.is_set()):
                raise
            stopped_early = True  # the read budget ran out inside a query
        if stopped_early and progress['scanned'] == 0 and not (cancel and cancel.is_set()):
            meta['scan_handoff'] = True  # too big for one slice: the next refresh reads it from checkpoints
        # Asked again, because a session that changed place in its lineage puts its descendants back.
        pending = len(current.changed(session_baseline.load(cache)))
        total = len(current.sessions)
        meta['total_sessions'], meta['indexed_sessions'] = total, total - pending
        meta['delta_pending'] = bool(pending)  # started work, so the warmer finishes it
        if not pending:
            meta['source_signature'] = signature
            meta['last_message_id'], meta['last_session_rowid'] = max_msg_id, max_sess_rowid
            self._reverify_oldest(cache, scan, budget - progress['scanned'], deadline)
        inc = bool(pending or meta.get('incomplete_segments'))
        meta.update(partial=inc, refresh_status='partial' if inc else 'ready', updated_at=time.time())
        return True

    def _reverify_due(self, cache) -> bool:
        """Whether a session is owed its ``REVERIFY_SECONDS`` read, which an unchanged source does not cancel."""
        try:
            return self.files_index and bool(session_baseline.oldest(cache, time.time() - REVERIFY_SECONDS, 1))
        except sqlite3.OperationalError as exc:
            if not self._is_missing_schema_error(exc): raise
            return False  # written by an older runtime and not opened for writing since

    @staticmethod
    def _reverify_oldest(cache, scan, room, deadline):
        for sid in session_baseline.oldest(cache, time.time() - REVERIFY_SECONDS, room):
            if time.monotonic() > deadline:
                return
            try:
                stopped = scan([sid], deadline)
            except sqlite3.OperationalError:
                stopped = True
            if stopped:
                # Not in the time that was left. Unverified, it is ordinary work for the next change.
                session_baseline.forget(cache, [sid])
                return

    def _begin_epoch(self, cache, source, meta, signature):
        total = source.execute('SELECT COUNT(*) FROM sessions').fetchone()[0]
        start_msg_id, start_sess_rowid = self._high_water_marks(source)
        meta.update(scan_signature=signature,scan_before=None,indexed_sessions=0,incomplete_segments=False,
                    total_sessions=total,scan_epoch=meta['scan_epoch']+1,scan_cleanup=0,incomplete_links=False,
                    scan_start_max_msg_id=start_msg_id,scan_start_max_sess_rowid=start_sess_rowid)
        if not meta.pop('scan_handoff', None) or meta.get('baseline_generation') != meta['generation']:
            return
        # Handed over for one large session: the ones already verified count as scanned.
        state = session_baseline.read_source_state(source)
        if state.provable:
            verified = state.sessions.keys() - set(state.changed(session_baseline.load(cache)))
            cache.executemany('UPDATE session_nodes SET scan_epoch=? WHERE sid=?', [(meta['scan_epoch'], sid) for sid in verified])
            meta.update(scan_delta=True, indexed_sessions=len(verified))

    @staticmethod
    def _epoch_page(cache, source, meta, selection, budget):
        """The next sessions of the epoch, newest first, one more than *budget*."""
        before, where, params = meta.get('scan_before'), '', ()
        if meta.get('scan_delta'):
            if meta.get('scan_session'):
                before = meta['scan_session']['scan_rowid'] + 1  # finish it before anything that changed since
            state = session_baseline.read_source_state(source)
            rowids = [state.sessions[sid][0] for sid in state.changed(session_baseline.load(cache))]
            params = [rowid for rowid in rowids if before is None or rowid < before][:budget + 1]
            where = f" WHERE rowid IN ({','.join('?' for _ in params)})"
        elif before is not None:
            where, params = ' WHERE rowid<?', (before,)
        return [dict(r) for r in source.execute('SELECT '+selection+' FROM sessions'+where+' ORDER BY rowid DESC LIMIT ?',(*params,budget+1))]

    def refresh(self,max_sessions=20,cancel=None):
        if not self.lock.acquire(blocking=False): return
        source=None
        try:
            deadline=time.monotonic()+REFRESH_SECONDS
            signature=source_signature(self.home,ignore_empty_wal=self.files_index)
            grant_signature=self._grant_signature()
            with self.connection() as cache:
                meta=self._meta(cache)
                self._adopt_legacy_grant(cache,meta)
                previous=meta.copy()
                # Old runtimes upsert metadata without removing unknown keys.
                # Their lineage write is the signal to rebuild after rollback.
                legacy=cache.execute("SELECT 1 FROM meta WHERE key='lineage'").fetchone() is not None
                if (not legacy and meta.get('scan_version')==self.scan_version and meta.get('source_signature')==signature
                    and meta.get('grant_signature')==grant_signature and 'scan_signature' not in meta
                    and meta.get('refresh_status') in {'ready','partial'} and not self._reverify_due(cache)):
                    self._seed_cursors_if_current(cache, meta, previous)
                    return
                if legacy or meta.get('grant_signature')!=grant_signature or meta.get('scan_version')!=self.scan_version:
                    reconcile_legacy=legacy or meta.get('scan_version')!=self.scan_version
                    generation=meta.get('generation') if meta.get('grant_signature')==grant_signature else None
                    epoch=cache.execute('SELECT COALESCE(MAX(scan_epoch),0) FROM session_nodes').fetchone()[0]
                    meta=self._reset_meta(meta,grant_signature,generation,epoch)
                    if reconcile_legacy and cache.execute('SELECT 1 FROM segments LIMIT 1').fetchone():
                        meta['legacy_after']=None
                    cache.execute('DELETE FROM staged')
                    cache.execute('DELETE FROM publication')
                    cache.execute('DELETE FROM prepared_entries')
                    cache.execute('DELETE FROM prepared_occurrences')
                    cache.execute('DELETE FROM session_baseline')
                    cache.execute("DELETE FROM meta WHERE key='lineage'")
                if not (self.home/'state.db').is_file() or (self.home/'state.db').is_symlink():
                    meta.update(partial=True,refresh_status='source_missing',generation=None,updated_at=None)
                    self._save(cache,meta,previous); return
                meta['generation']=meta.get('generation') or digest([grant_signature,2])
                try:
                    deadline=time.monotonic()+REFRESH_SECONDS
                    hard_deadline=deadline+5.0
                    units=0
                    source=sqlite3.connect(read_only_db_uri(self.home/'state.db'),uri=True,timeout=1.0)
                    source.row_factory=sqlite3.Row
                    source.set_progress_handler(lambda: int(bool(cancel and cancel.is_set()) or time.monotonic()>(deadline if units>0 else hard_deadline)),1000)
                    source.execute('BEGIN')
                    budget=max(0,min(max_sessions,100))
                    if self._try_incremental_refresh(cache, source, meta, signature, budget, deadline, hard_deadline, cancel):
                        self._save(cache, meta, previous)
                        return
                    session_columns, selection = self._session_select_columns(source)
                    if 'scan_signature' not in meta: self._begin_epoch(cache,source,meta,signature)
                    sessions=self._epoch_page(cache,source,meta,selection,budget)
                    if meta.get('scan_session') and (not sessions or sessions[0]['id']!=meta['scan_session']['id']):
                        cache.execute('DELETE FROM staged')
                        cache.execute('DELETE FROM publication'); cache.execute('DELETE FROM prepared_entries')
                        cache.execute('DELETE FROM prepared_occurrences')
                        meta.pop('scan_session',None); meta.pop('scan_after',None)
                    columns={r[1] for r in source.execute('PRAGMA table_info(messages)')}
                    lineage_nodes={}
                    def _same_scan_session(prev,cur):
                        if not isinstance(prev,dict): return False
                        keys=('id','cwd','parent_session_id','end_reason','archived','hidden','source','delegate_child')
                        return all(prev.get(k)==cur.get(k) for k in keys)
                    for session in sessions[:budget]:
                        if (units>0 and time.monotonic()>deadline) or (cancel and cancel.is_set()): break
                        sid=session['id']
                        if session.get('archived') or session.get('hidden'):
                            has_segment=cache.execute('SELECT 1 FROM segments WHERE sid=? LIMIT 1',(sid,)).fetchone() is not None
                            if not has_segment:
                                if (meta.get('scan_session') or {}).get('id')==sid:
                                    cache.execute('DELETE FROM staged WHERE sid=?',(sid,))
                                    cache.execute('DELETE FROM publication WHERE sid=?',(sid,))
                                    cache.execute('DELETE FROM prepared_entries WHERE sid=?',(sid,))
                                    cache.execute('DELETE FROM prepared_occurrences WHERE sid=?',(sid,))
                                if self._remember_session(cache,session,meta['scan_epoch']):
                                    meta['index_revision']=digest([meta.get('index_revision'),sid,time.time_ns()])
                                meta['scan_coverage']={}
                                if self._publish_coverage(cache,session,meta):
                                    meta['index_revision']=digest([meta.get('index_revision'),sid,time.time_ns()])
                                self._remember_mark(cache,sid,self._mark(source,sid))
                                meta.update(scan_before=session['scan_rowid'],indexed_sessions=meta['indexed_sessions']+1)
                                meta.pop('scan_session',None); meta.pop('scan_after',None)
                                units+=1
                                continue
                        if not _same_scan_session(meta.get('scan_session'),session):
                            cache.execute('DELETE FROM staged')
                            cache.execute('DELETE FROM publication'); cache.execute('DELETE FROM prepared_entries')
                            cache.execute('DELETE FROM prepared_occurrences')
                            meta.update(scan_session=session,scan_after=-1,scan_coverage={},scan_fingerprint=self._mark(source,sid))
                        elif meta.get('scan_session')!=session:
                            meta['scan_session']=session
                        if self._remember_session(cache,session,meta['scan_epoch']):
                            meta['index_revision']=digest([meta.get('index_revision'),sid,time.time_ns()])
                        if session.get('archived') or session.get('hidden'):
                            messages,last,more=[],meta['scan_after'],False
                        else:
                            messages,last,more=self._messages(source,columns,sid,meta['scan_after'],deadline=deadline if units>0 else hard_deadline,cancel=cancel)
                        status={}
                        # Outside the projection guard: a source read error must abort
                        # this refresh, never publish the session as empty.
                        root=self._lineage_root(source,session_columns,session,lineage_nodes)
                        try:
                            rows=self._project_segment(session,messages,root,status)
                        except Exception as exc:
                            LOG.warning('deliverables projection skipped one message segment: %s',type(exc).__name__)
                            rows=[]; status['partial']=True
                        self._stage(cache,sid,rows)
                        meta['scan_after']=last
                        meta['incomplete_segments']=meta['incomplete_segments'] or status.get('partial',False)
                        self._stage_coverage(meta,status)
                        meta['incomplete_links']=meta.get('incomplete_links',False) or status.get('links_partial',False)
                        meta['links_partial']=meta['incomplete_links']
                        units+=1
                        if more: break
                        publish_deadline=hard_deadline if units==1 else deadline
                        published=self._publish(cache,sid,meta['generation'],publish_deadline,cancel)
                        if published is None: break
                        published=self._publish_coverage(cache,session,meta) or published
                        self._remember_mark(cache,sid,meta.pop('scan_fingerprint',None))
                        meta.update(scan_before=session['scan_rowid'],indexed_sessions=meta['indexed_sessions']+1)
                        meta.pop('scan_session',None); meta.pop('scan_after',None)
                        if published: meta['index_revision']=digest([meta.get('index_revision'),sid,time.time_ns()])
                    remaining=bool(meta.get('scan_session')) or units<len(sessions)
                    if not remaining and 'legacy_after' in meta:
                        # Old segments may have no node, including deleted source
                        # sessions. Reconcile them once via a bounded cache keyset.
                        after=meta['legacy_after']
                        clause='' if after is None else ' WHERE sid>?'
                        args=() if after is None else (after,)
                        legacy_sids=list(cache.execute('SELECT sid FROM segments'+clause+' ORDER BY sid LIMIT ?',(*args,budget-units+1)))
                        checked=0
                        for (sid,) in legacy_sids[:budget-units]:
                            if time.monotonic()>deadline or (cancel and cancel.is_set()): break
                            self._reconcile_session(cache,source,selection,sid,meta)
                            meta['legacy_after']=sid
                            checked+=1; units+=1
                        remaining=checked<len(legacy_sids)
                        if not remaining: meta.pop('legacy_after')
                    if not remaining:
                        # Only old, unvisited nodes need checking. The epoch index
                        # avoids a full cache sweep, including after a v2 upgrade.
                        stale=list(cache.execute('SELECT sid FROM session_nodes WHERE scan_epoch<? ORDER BY scan_epoch,sid LIMIT ?',
                                                 (meta['scan_epoch'],budget-units+1)))
                        cleaned=0
                        for (sid,) in stale[:budget-units]:
                            if time.monotonic()>deadline or (cancel and cancel.is_set()): break
                            self._reconcile_session(cache,source,selection,sid,meta)
                            cleaned+=1
                        remaining=cleaned<len(stale)
                    if not remaining:
                        self._finish_scan(meta)
                    meta.update(partial=remaining or meta['incomplete_segments'],refresh_status='partial' if remaining or meta['incomplete_segments'] else 'ready',updated_at=time.time())
                except sqlite3.Error as exc:
                    # A busy writer or expired read budget must not erase published files.
                    meta.update(partial=True,refresh_status='partial' if 'interrupt' in str(exc) else 'source_unavailable')
                self._save(cache,meta,previous)
        finally:
            if source: source.close()
            self.lock.release()

    def _clear_session_staging(self, cache, sid):
        cache.execute('DELETE FROM staged WHERE sid=?', (sid,))
        cache.execute('DELETE FROM publication WHERE sid=?', (sid,))
        cache.execute('DELETE FROM prepared_entries WHERE sid=?', (sid,))
        cache.execute('DELETE FROM prepared_occurrences WHERE sid=?', (sid,))

    def _refresh_one_recent_session(self, cache, source, session_columns, msg_columns, session, meta, lineage_nodes, deadline, cancel):
        """Rescan one session atomically for delta catch-up without touching scan_signature."""
        sid = session['id']
        epoch = int(meta.get('scan_epoch') or 0)
        mark = session_baseline.fingerprint(source, sid)
        if session.get('archived') or session.get('hidden'):
            has_segment = cache.execute('SELECT 1 FROM segments WHERE sid=? LIMIT 1', (sid,)).fetchone() is not None
            if not has_segment:
                changed = self._remember_session(cache, session, epoch)
                meta['scan_coverage'] = {}
                changed = self._publish_coverage(cache, session, meta) or changed
                session_baseline.remember(cache, sid, mark)
                return True, changed
        self._clear_session_staging(cache, sid)
        meta['scan_coverage'] = {}
        node_changed = self._remember_session(cache, session, epoch)
        if node_changed:
            session_baseline.forget(cache, self._descendants(cache, sid))  # their lineage root may have moved
        root = self._lineage_root(source, session_columns, session, lineage_nodes)
        after = -1
        incomplete = False
        if not (session.get('archived') or session.get('hidden')):
            while True:
                if cancel and cancel.is_set():
                    incomplete = True
                    break
                messages, last, more = self._messages(source, msg_columns, sid, after, deadline=deadline, cancel=cancel)
                status = {}
                try:
                    rows = self._project_segment(session, messages, root, status)
                except Exception as exc:  # health: allow BLE001 -- malformed segment must not abort delta catch-up
                    LOG.warning('deliverables projection skipped one message segment: %s', type(exc).__name__)
                    rows = []
                    status['partial'] = True
                self._stage(cache, sid, rows)
                self._stage_coverage(meta, status)
                if status.get('partial'):
                    meta['incomplete_segments'] = True
                if status.get('links_partial'):
                    meta['incomplete_links'] = True
                    meta['links_partial'] = True
                after = last
                if not more:
                    break
                if time.monotonic() > deadline:
                    incomplete = True
                    break
        if incomplete:
            self._clear_session_staging(cache, sid)
            meta.pop('scan_coverage', None)
            return False, False
        published = None
        while published is None:
            if (cancel and cancel.is_set()) or time.monotonic() > deadline:
                self._clear_session_staging(cache, sid)
                meta.pop('scan_coverage', None)
                return False, False
            published = self._publish(cache, sid, meta['generation'], deadline, cancel)
        cov_changed = self._publish_coverage(cache, session, meta)
        session_baseline.remember(cache, sid, mark)
        meta.pop('scan_coverage', None)
        return True, bool(node_changed or published or cov_changed)

    def _select_recent_dirty(self, source, meta, budget):
        """Return (msg_targets, sess_targets, msg_more, sess_more) strictly above stored cursors."""
        last_msg_id = int(meta['last_message_id'])
        last_sess_rowid = int(meta['last_session_rowid'])
        msg_rows = list(source.execute(
            'SELECT session_id, MAX(id) AS max_mid FROM messages WHERE id > ? GROUP BY session_id ORDER BY max_mid ASC LIMIT ?',
            (last_msg_id, budget + 1),
        ))
        sess_rows = list(source.execute(
            'SELECT id, rowid FROM sessions WHERE rowid > ? ORDER BY rowid ASC LIMIT ?',
            (last_sess_rowid, budget + 1),
        ))
        msg_more = len(msg_rows) > budget
        sess_more = len(sess_rows) > budget
        msg_targets = [(r[0], int(r[1])) for r in msg_rows[:budget]]
        sess_targets = [(r[0], int(r[1])) for r in sess_rows[:budget]]
        return msg_targets, sess_targets, msg_more, sess_more

    def _process_recent_targets(
        self, cache, source, selection, session_columns, msg_columns, targets,
        meta, lineage_nodes, seen_sids, *, budget, deadline, cancel,
        cursor_key, progress, hard_deadline=None,
    ):
        """Process one ordered batch of dirty sessions; ``meta[cursor_key]``, when given, follows each completed one."""
        stopped_early = False

        def advance(marker):
            if cursor_key:
                meta[cursor_key] = max(int(meta[cursor_key]), marker)

        for sid, marker in targets:
            if cancel and cancel.is_set():
                stopped_early = True
                break
            if progress['scanned'] >= budget or (progress['scanned'] > 0 and time.monotonic() > deadline):
                stopped_early = True
                break
            if sid in seen_sids:
                advance(marker)
                continue
            row = source.execute('SELECT ' + selection + ' FROM sessions WHERE id=?', (sid,)).fetchone()
            if row is None:
                advance(marker)
                continue
            first_deadline = hard_deadline if hard_deadline is not None else max(deadline, time.monotonic() + 2.0)
            sess_deadline = first_deadline if progress['scanned'] == 0 else deadline
            ok, changed = self._refresh_one_recent_session(
                cache, source, session_columns, msg_columns, dict(row), meta, lineage_nodes, sess_deadline, cancel
            )
            if not ok:
                stopped_early = True
                break
            seen_sids.add(sid)
            progress['scanned'] += 1
            if changed:
                progress['changed'] = True
                meta['index_revision'] = digest([meta.get('index_revision'), sid, time.time_ns()])
            advance(marker)
        return stopped_early

    def _recent_index_ready(self, cache, meta) -> bool:
        legacy = cache.execute("SELECT 1 FROM meta WHERE key='lineage'").fetchone() is not None
        return not (
            legacy
            or not self._grants_current(meta)
            or meta.get('scan_version') != self.scan_version
            or 'scan_signature' in meta
            or not meta.get('generation')
        )

    def refresh_recent(self, max_sessions=25, cancel=None):
        """Bounded dirty-session delta pass using stored high-water cursors.

        Scans only sessions with new ``messages.id`` or new ``sessions.rowid``
        without setting ``scan_signature`` / ``warm_pending`` or overwriting
        ``source_signature``: only ``refresh()`` compares the rest of the source and may do that.
        When cursors are absent on an existing index, returns ``needs_full_seed=True``
        so the warmer runs a bounded full ``refresh()`` to seed them accurately.
        """
        state_path = self.home / 'state.db'
        if not state_path.is_file() or state_path.is_symlink():
            return {'status': 'skipped', 'changed': False, 'scanned': 0, 'more': False, 'needs_full_seed': False}
        if self.snapshot().get('warm_pending'):
            return {'status': 'skipped', 'changed': False, 'scanned': 0, 'more': False, 'needs_full_seed': False}
        if not self.lock.acquire(blocking=False):
            return {'status': 'busy', 'changed': False, 'scanned': 0, 'more': False, 'needs_full_seed': False}
        from hermes_cli.sqlite_safe_read import connect_tracked
        source = None
        try:
            budget = max(1, min(int(max_sessions), 100))
            with self.connection() as cache:
                meta = self._meta(cache)
                self._adopt_legacy_grant(cache, meta)
                previous = meta.copy()
                if not self._recent_index_ready(cache, meta):
                    return {'status': 'skipped', 'changed': False, 'scanned': 0, 'more': False, 'needs_full_seed': False}
                if 'last_message_id' not in meta or 'last_session_rowid' not in meta:
                    return {'status': 'needs_seed', 'changed': False, 'scanned': 0, 'more': True, 'needs_full_seed': True}
                progress = {'scanned': 0, 'changed': False}
                stopped_early = False
                msg_more = False
                sess_more = False
                try:
                    source = connect_tracked(read_only_db_uri(state_path), tracking_path=state_path, uri=True, timeout=1.0)
                    source.row_factory = sqlite3.Row
                    deadline = time.monotonic() + 2.5
                    hard_deadline = deadline + 5.0
                    source.set_progress_handler(
                        lambda: int(bool(cancel and cancel.is_set()) or time.monotonic() > (deadline if progress['scanned'] > 0 else hard_deadline)),
                        1000,
                    )
                    source.execute('BEGIN')
                    session_columns, selection = self._session_select_columns(source)
                    msg_columns = {r[1] for r in source.execute('PRAGMA table_info(messages)')}
                    msg_targets, sess_targets, msg_more, sess_more = self._select_recent_dirty(source, meta, budget)
                    if not msg_targets and not sess_targets:
                        return {'status': 'idle', 'changed': False, 'scanned': 0, 'more': False, 'needs_full_seed': False}
                    lineage_nodes = {}
                    seen_sids = set()
                    stopped_early = self._process_recent_targets(
                        cache, source, selection, session_columns, msg_columns, msg_targets,
                        meta, lineage_nodes, seen_sids,
                        budget=budget, deadline=deadline, hard_deadline=hard_deadline, cancel=cancel,
                        cursor_key='last_message_id', progress=progress,
                    )
                    if not stopped_early and not msg_more:
                        stopped_early = self._process_recent_targets(
                            cache, source, selection, session_columns, msg_columns, sess_targets,
                            meta, lineage_nodes, seen_sids,
                            budget=budget, deadline=deadline, hard_deadline=hard_deadline, cancel=cancel,
                            cursor_key='last_session_rowid', progress=progress,
                        )
                    if progress['scanned'] > 0:
                        meta['updated_at'] = time.time()
                except sqlite3.Error:
                    meta.pop('scan_coverage', None)
                    # Keep meta coherent with any sessions already published in this transaction.
                    if progress['changed'] or progress['scanned'] > 0 or meta != previous:
                        if progress['scanned'] > 0:
                            meta['updated_at'] = time.time()
                        self._save(cache, meta, previous)
                    else:
                        cache.rollback()
                    return {
                        'status': 'error',
                        'changed': progress['changed'],
                        'scanned': progress['scanned'],
                        'more': True,
                        'needs_full_seed': False,
                    }
                # An oversized first target that cannot finish in one slice hands off to checkpointed refresh().
                needs_handoff = bool(stopped_early and progress['scanned'] == 0 and not (cancel and cancel.is_set()))
                self._save(cache, meta, previous)
                return {
                    'status': 'needs_seed' if needs_handoff else ('updated' if progress['changed'] else 'idle'),
                    'changed': progress['changed'],
                    'scanned': progress['scanned'],
                    'more': False if needs_handoff else bool(msg_more or sess_more or stopped_early),
                    'needs_full_seed': needs_handoff,
                }
        finally:
            if source:
                source.close()
            self.lock.release()

    @staticmethod
    def _is_missing_schema_error(exc):
        msg=str(exc).lower()
        return 'no such table' in msg or 'file is not a database' in msg or 'not a database' in msg

    def snapshot_inputs(self):
        """The parts of a snapshot that can change without an index commit."""
        return source_signature(self.home, ignore_empty_wal=self.files_index), self._grant_signature(), self.scan_version

    def snapshot(self, connection=None):
        meta={}; legacy=False; publication=None; reverify_due=False
        if connection is not None:
            meta=self._meta(connection)
            legacy=connection.execute("SELECT 1 FROM meta WHERE key='lineage'").fetchone() is not None
            publication=connection.execute('SELECT sid,after_id FROM publication ORDER BY sid LIMIT 1').fetchone()
            reverify_due=self._reverify_due(connection)
        else:
            try:
                with self.connection(read_only=True) as db:
                    meta=self._meta(db)
                    legacy=db.execute("SELECT 1 FROM meta WHERE key='lineage'").fetchone() is not None
                    publication=db.execute('SELECT sid,after_id FROM publication ORDER BY sid LIMIT 1').fetchone()
                    reverify_due=self._reverify_due(db)
            except FileNotFoundError:
                pass
            except sqlite3.DatabaseError as exc:
                if not self._is_missing_schema_error(exc): raise
        source_available=(self.home/'state.db').is_file() and not (self.home/'state.db').is_symlink()
        signature, _grants, version = self.snapshot_inputs()
        grants_current=self._grants_current(meta)
        source_current=meta.get('source_signature')==signature
        scan_current=not legacy and meta.get('scan_version')==version
        if not grants_current or not source_available:
            meta.update(partial=True,refresh_status='refresh_pending',generation=None)
        elif not source_current or not scan_current:
            meta.update(partial=True,refresh_status='refresh_pending')
        # Partial projection (e.g. malformed saved data) is not unfinished work.
        # Clients can stop polling it, while long sessions keep advancing even
        # before their first complete projection increments indexed_sessions.
        meta['refresh_pending']=source_available and (not grants_current or not source_current or not scan_current or 'scan_signature' in meta
                                                    or reverify_due)
        # Work the background warmer finishes on its own: a grant or scan-version change, or a
        # started pass, or a session owed its periodic read, which no source change will announce.
        # Plain state.db churn is left to the next Files open (round 9 U29).
        meta['warm_pending']=source_available and (not grants_current or not scan_current or 'scan_signature' in meta
                                                 or reverify_due or bool(meta.get('scan_handoff') or meta.get('delta_pending')))
        meta['refresh_progress']=digest([meta.get('scan_signature'),meta.get('scan_before'),(meta.get('scan_session') or {}).get('id'),meta.get('scan_after'),meta.get('scan_cleanup'),publication])
        return meta

    def _exists(self,row):
        """True unless a workspace file row names a path that is not a regular file inside its
        workspace right now. Use the transport's descriptor-relative/no-follow check."""
        if row.get('kind')=='remote_media':
            # Unencoded quotes, brackets and backticks are not legal in a URL: such a row is
            # code cut out of a test or a log (`x.png'}])[0]['kind']`), never a delivery.
            url=row.get('url')
            if not isinstance(url,str): return False
            try: tail=urlsplit(url); tail=tail.path+tail.query+tail.fragment
            except ValueError: return False
            return not any(c in tail for c in '\'"`[]{}<>\\ ')
        if row.get('kind')!='file': return True
        root=next((w.get('root_path') for w in self.workspaces if w.get('id')==row.get('workspace_id')),None)
        relative=row.get('relative_path')
        if not root or not isinstance(relative,str) or not relative: return False
        try:
            fd=open_beneath(root,relative,reveal=True)
        except (OSError,HTTPException):
            return False
        try:
            if row.get('width') is None and is_image(row.get('display_name'), row.get('display_type')):
                dims = probe_fd_dimensions(fd)
                if dims is not None:
                    row['width'], row['height'] = dims
        finally:
            os.close(fd)
        return True

    def check_page_files(self, items):
        """Recheck mention targets on every page, opening each parent only once.

        Cache entries describe earlier deliveries. Never reuse an open descriptor
        across requests or take a saved path as evidence that it is still there.
        """
        roots = {w['id']: w.get('root_path') for w in self.workspaces}
        groups = {}
        for row in items:
            if row.get('kind') != 'file' or row.get('message_id') is None:
                continue
            root = roots.get(row.get('workspace_id'))
            try:
                components = parts(row.get('relative_path'))
            except HTTPException:
                components = []
            if not root or not components:
                row['mention_text'] = None
                continue
            parent = (root, '/'.join(components[:-1]))
            groups.setdefault(parent, []).append((components[-1], row))
        for (root, directory), entries in groups.items():
            try:
                parent_fd = open_beneath(root, directory, directory=True)
            except (OSError, HTTPException):
                for _, row in entries:
                    row['mention_text'] = None
                continue
            try:
                for leaf, row in entries:
                    self._check_page_file(parent_fd, leaf, row)
            finally:
                os.close(parent_fd)

    def _check_page_file(self, parent_fd, leaf, row):
        try:
            fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
        except OSError:
            row['mention_text'] = None
            return
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                row['mention_text'] = None
                return
            if not row.get('mention_text'):
                row['mention_text'] = mention_target(self, row)
            if row.get('width') is None and is_image(row.get('display_name'), row.get('display_type')):
                dims = probe_fd_dimensions(fd)
                if dims is not None:
                    row['width'], row['height'] = dims
        finally:
            os.close(fd)

    def _artifacts(self,db,generation,keys):
        """Every published version row of each artifact, as {key: [version, ...]} in
        message order. One version per body: a re-emitted body keeps its first place."""
        keys=sorted({k for k in keys if isinstance(k,str)})
        if not keys: return {}
        found={key:{} for key in keys}
        # Served by the partial index entries_artifact; never reads inline bodies.
        sql=("SELECT id,sid,recent,search,json_extract(data,'$.byte_size'),json_extract(data,'$.artifact_key'),"
             "json_extract(data,'$.version_hash'),json_extract(data,'$.artifact_first_seen') FROM entries "
             "WHERE generation=? AND kind='inline_content' AND json_extract(data,'$.artifact_key') IN ("+','.join('?' for _ in keys)+')')
        for rid,sid,recent,search,size,key,version_hash,first in db.execute(sql,(generation,*keys)):
            first=json.loads(first) if first else None
            if not isinstance(first,list) or len(first)!=4: continue
            found[key].setdefault(version_hash,[]).append({'id':rid,'sid':sid,'recent':bool(recent),'search':search or '','byte_size':size or 0,'first':first})
        place=lambda r:(r['first'],r['id'])
        result={}
        for key,bodies in found.items():
            # A version sits where its body first appeared; every row of the body is kept.
            ordered=sorted(({**min(rows,key=place),'version_hash':version_hash,'rows':rows} for version_hash,rows in bodies.items()),key=place)
            for index,version in enumerate(ordered,1): version['index']=index
            result[key]=ordered
        return result

    def versions(self,artifact_key):
        """Versions of one inline artifact in message order, newest 20 kept (Desktop's cap)."""
        if not isinstance(artifact_key,str) or not 1<=len(artifact_key)<=128:
            raise HTTPException(400,'Invalid artifact key')
        meta=self.snapshot()
        deadline=time.monotonic()+REFRESH_SECONDS
        ordered=[]
        try:
            with self.connection(read_only=True) as db:
                db.set_progress_handler(lambda:int(time.monotonic()>deadline),1000)
                ordered=self._artifacts(db,meta.get('generation'),[artifact_key]).get(artifact_key,[])
        except FileNotFoundError:
            ordered=[]
        except sqlite3.DatabaseError as exc:
            if not self._is_missing_schema_error(exc): raise
        kept=ordered[-MAX_ARTIFACT_VERSIONS:]
        items=[{'id':v['id'],'version_index':v['index'],'version_hash':v['version_hash'],'observed_at':v['first'][0] or None,
                'stored_session_id':v['sid'],'message_id':v['first'][3],'byte_size':v['byte_size']} for v in kept]
        return {'items':items,'version_count':len(ordered),'partial':len(kept)<len(ordered) or bool(meta.get('partial',True))}

    def query(self,workspace_id=None,session_id=None,kind=None,q='',cursor=None,limit=50,reveal=False,media_type=None):
        if not 1<=limit<=200 or len(q)>256 or kind not in (None,'file','remote_media','inline_content') or media_type not in (None,'image'):
            raise HTTPException(400,'Invalid deliverables query')
        if workspace_id and workspace_id not in {w['id'] for w in self.workspaces}: raise HTTPException(404,'Workspace not found')
        meta=self.snapshot()
        scope=[self.profile,str(self.home),workspace_id,session_id,kind,q,reveal,meta.get('index_revision')]
        if media_type is not None: scope.append(media_type)
        after=query_cursor(cursor,meta.get('generation'),scope)
        deadline=time.monotonic()+REFRESH_SECONDS
        try:
            with self.connection(read_only=True) as db:
                db.set_progress_handler(lambda:int(time.monotonic()>deadline),1000)
                lineage=self._lineage(db,session_id) if session_id else None
                clauses=["generation=?", "kind IN ('file','remote_media','inline_content')"]; params=[meta.get('generation')]
                if not reveal: clauses.append('private=0')
                for column,value in [('workspace_id',workspace_id),('kind',kind)]:
                    if value is not None: clauses.append(column+'=?'); params.append(value)
                if lineage:
                    clauses.append('sid IN ('+','.join('?' for _ in lineage)+')'); params.extend(sorted(lineage))
                else: clauses.append('recent=1')
                if media_type == 'image':
                    db.create_function('is_image',2,is_image,deterministic=True)
                    clauses.append("is_image(json_extract(data,'$.display_name'),json_extract(data,'$.display_type'))=1")
                if q: clauses.append('instr(search,?)>0'); params.append(q.casefold())
                where=' AND '.join(clauses)
                outer='rank=1'
                if after:
                    outer+=' AND (sort_time,id)>(?,?)'; params.extend(after)
                sql='WITH ranked AS (SELECT id,sort_time,data,ROW_NUMBER() OVER (PARTITION BY id ORDER BY recent DESC,sort_time,sid) rank FROM entries WHERE '+where+') SELECT id,sort_time,data FROM ranked WHERE '+outer+' ORDER BY sort_time,id LIMIT ?'
                validates=not lineage
                window=limit*RECENT_SCAN_FACTOR if validates else limit
                candidates=list(db.execute(sql,(*params,window+1)))
                fetched=[]; last=None; more=len(candidates)>window
                parsed=[(rid,sort_time,data,json.loads(data)) for rid,sort_time,data in candidates[:window]]
                artifacts=self._artifacts(db,meta.get('generation'),[row.get('artifact_key') for *_,row in parsed])
                for rid,sort_time,data,row in parsed:
                    if len(fetched)>=limit:
                        more=True; break
                    last=(sort_time,rid)
                    if validates and (not self._exists(row) or superseded(row,artifacts.get(row.get('artifact_key')),q)): continue
                    if validates and row.get('kind')=='file': row['availability']='available'
                    fetched.append((rid,sort_time,row))
                items=[]
                histories={rid: [] for rid, _, _ in fetched[:limit]}
                if histories:
                    # Each correlated keyset stops at 21 rows; bodies outside that
                    # bound are never hydrated, even for heavily repeated files.
                    values=','.join('(?,?)' for _ in histories)
                    args=[value for ordinal,rid in enumerate(histories) for value in (rid,ordinal)]
                    history_sql='WITH requested(id,ordinal) AS (VALUES '+values+') SELECT requested.id,e.data FROM requested JOIN entries e ON e.rowid IN (SELECT rowid FROM entries WHERE generation=? AND id=requested.id ORDER BY sort_time LIMIT 21) ORDER BY requested.ordinal,e.sort_time,e.rowid'
                    for rid,data in db.execute(history_sql,(*args,meta.get('generation'))):
                        histories[rid].append((data,))
                for rid,sort_time,row in fetched[:limit]:
                    # Occurrence history is bounded independently of file count.
                    history={}
                    history_rows=histories[rid]
                    for (other,) in history_rows[:20]:
                        for occurrence in json.loads(other)['occurrences']:
                            if lineage and occurrence['stored_session_id'] not in lineage: continue
                            if len(history)<100: history[occurrence['id']]=occurrence
                    row['occurrences']=list(history.values())
                    row['occurrences_partial']=row.get('occurrences_partial',False) or len(history)>=100 or len(history_rows)>20
                    versions=artifacts.get(row.get('artifact_key'))
                    if versions:
                        row['version_count']=len(versions)
                        row['version_index']=next((v['index'] for v in versions if v['version_hash']==row.get('version_hash')),None)
                    row.pop('artifact_first_seen',None)
                    if (not validates and row.get('kind')=='file' and row.get('width') is None
                            and is_image(row.get('display_name'), row.get('display_type'))):
                        self._exists(row)
                    items.append(row)
        except FileNotFoundError:
            items=[]; fetched=[]; meta.setdefault('partial',True)
            last=None; more=False
        except sqlite3.DatabaseError as exc:
            if 'interrupt' in str(exc):
                items=[]; fetched=[]; meta.update(partial=True,refresh_status='query_budget_exceeded')
                last=None; more=False
            elif self._is_missing_schema_error(exc):
                items=[]; fetched=[]; meta.setdefault('partial',True)
                last=None; more=False
            else: raise
        next_cursor=base64.urlsafe_b64encode(json.dumps({'scope':scope,'after':[last[0],last[1]]}).encode()).decode() if more and last else None
        return {'items':items,'next_cursor':next_cursor,'coverage':{'indexed_sessions':meta.get('indexed_sessions',0),'total_sessions':meta.get('total_sessions'),'session_cap':None,'refresh_pending':meta['refresh_pending'],'refresh_progress':meta['refresh_progress']},'index_revision':meta.get('index_revision'),'updated_at':meta.get('updated_at'),'partial':meta.get('partial',True),'refresh_status':meta.get('refresh_status','cold')}

    def file_target(self,rid,reveal=False):
        meta=self.snapshot()
        result=None
        try:
            with self.connection(read_only=True) as db:
                result=db.execute('SELECT data FROM entries WHERE generation=? AND id=? AND kind=? LIMIT 1',(meta.get('generation'),rid,'file')).fetchone()
        except FileNotFoundError:
            result=None
        except sqlite3.DatabaseError as exc:
            if not self._is_missing_schema_error(exc): raise
        if not result: raise HTTPException(404,'File deliverable not found')
        row=json.loads(result[0])
        if row.get('private') and not reveal: raise HTTPException(403,'Explicit private reveal required')
        if row.get('availability')=='deleted': raise HTTPException(404,'File was deleted or moved')
        # Index-time 'unavailable' is history only: the file may have been saved since,
        # so check it live (bounded, workspace-contained) rather than trusting the stamp.
        if not self._exists(row): raise HTTPException(404,'File unavailable')
        return row['workspace_id'],row['relative_path']

    def content(self,rid,reveal=False):
        meta=self.snapshot()
        result=None
        try:
            with self.connection(read_only=True) as db:
                result=db.execute('SELECT data,inline_content FROM entries WHERE generation=? AND id=? AND kind=? AND (private=0 OR ?) LIMIT 1',(meta.get('generation'),rid,'inline_content',int(reveal))).fetchone()
        except FileNotFoundError:
            result=None
        except sqlite3.DatabaseError as exc:
            if not self._is_missing_schema_error(exc): raise
        if result:
            row=json.loads(result[0])
            return {'id':rid,'profile':self.profile,'content':result[1],'version_hash':row['version_hash'],'display_type':row['display_type'],'not_saved_to_workspace':True}
        raise HTTPException(404,'Inline deliverable not found')
