"""Bounded message-derived references. Arguments are intent, never success.

This is a rebuildable read model, not a file revision or canonical transcript.
Only saved assistant content, structured user attachments and recognized tool output are inspected.
"""
import bisect
import ipaddress
import json
import math
import mimetypes
import os
from pathlib import PurePosixPath
import re
from urllib.parse import urlsplit
from fastapi import HTTPException
from plugins.cloudseed_mobile.image_probe import probe_fd_dimensions
from plugins.cloudseed_mobile.workspace_files import digest, open_beneath, parts, suffix_allowed, workspace_aliases
from plugins.cloudseed_mobile.artifact_detect import artifact_slug, detect_artifact, display_name as artifact_display_name, fences

SCHEMA_VERSION=1
MAX_STRING=1024*1024
MAX_NODES=512
MAX_REFERENCES=500
MUTATIONS={'write_file':'created','write':'created','patch':'edited','edit':'edited','edit_file':'edited','move':'edited','move_file':'edited','delete':'edited','delete_file':'edited','read_file':'read'}
PRODUCERS={'image_generate','generate_image','image_gen','text_to_speech','write_file','pdf','render_pdf','render_html','create_chart','powerpoint','docx','xlsx','browser_vision','capture_screenshot','take_screenshot','screenshot'}
OUTPUT_KEYS={'path','file_path','output_path','output_file','saved_path','screenshot_path','artifact_path','generated_path','image','image_url','audio_path','video_path','download_url','media','url'}
# These tools echo files, transcripts, page text or arbitrary program stdout.
# A MEDIA example in that content is not a delivery by the enclosing tool.
CONTENT_READERS={
    'read_file','search_files','terminal','process','process_manage','execute_code',
    'web_extract','web_search','session_search','skill_view','skills_list',
    'skill_manage','read_terminal','read_window_below','delegate_task',
    'browser_exec','browser_cdp','browser_snapshot','browser_navigate',
    'browser_console','browser_click','browser_back','browser_scroll',
    'browser_press','browser_type','browser_get_images',
    'dbrain_search','dbrain_get','get_thread','get_message',
    'list_messages','search_messages','search_threads',
}


def is_image(display_name, mime):
    """Match the native reader's raster category; SVG stays a document."""
    extension = PurePosixPath(display_name or '').suffix.lower().lstrip('.')
    mime = (mime or '').lower().split(';', 1)[0].strip()
    if extension in {'svg','pdf','html','htm'} or mime in {'image/svg+xml','application/pdf','text/html'}:
        return False
    return extension in {'png','jpg','jpeg','gif','webp','heic','bmp','tiff','ico'} or mime.startswith('image/')


def decode(value):
    if isinstance(value,str) and len(value)<=MAX_STRING:
        try: return json.loads(value)
        except (ValueError,RecursionError): return value
    return value


def unwrap(value):
    value=decode(value)
    for _ in range(6):
        if isinstance(value,dict) and value.get('type')=='untrusted_tool_result':
            value=decode(value.get('content'))
        else: break
    return value


def visible(text):
    return re.sub(r'<(think|thinking|reasoning|scratchpad)\b[^>]*>.*?(?:</\1>|$)','',text,flags=re.DOTALL|re.IGNORECASE)


def strings(value,status=None):
    """Bounded scan of one message. Depth/node/length cut-offs set status['truncated'] (a
    per-message scan detail), not 'partial', which means unindexed coverage the UI must flag."""
    status={} if status is None else status
    stack=[(decode(value),0,None)]; visited=0
    while stack and visited<MAX_NODES:
        value,depth,key=stack.pop(); visited+=1
        if depth>6:
            status['truncated']=True; continue
        if isinstance(value,dict):
            kind=value.get('type')
            if isinstance(kind,str) and kind in {'reasoning','thinking','scratchpad'}: continue
            if len(value)>MAX_NODES: status['truncated']=True
            stack.extend((v,depth+1,k) for k,v in list(value.items())[:MAX_NODES] if k not in {'reasoning','reasoning_content','scratchpad'})
        elif isinstance(value,list):
            if len(value)>MAX_NODES: status['truncated']=True
            stack.extend((v,depth+1,key) for v in value[:MAX_NODES])
        elif isinstance(value,str) and len(value)<=MAX_STRING:
            parsed=decode(value)
            if isinstance(parsed,(dict,list)): stack.append((parsed,depth+1,key))
            else: yield key,value
        elif isinstance(value,str): status['truncated']=True
    if stack: status['truncated']=True


MEDIA_DELIVERY_EXTS = 'png jpg jpeg gif webp bmp tiff svg mp4 mov avi mkv webm 3gp mp3 m2a wav ogg opus m4a flac pdf docx doc odt rtf txt md epub xlsx xls ods csv tsv json xml yaml yml kmz kml geojson gpx pptx ppt odp key zip tar gz tgz bz2 xz 7z rar apk ipa html htm'.split()
_MEDIA_EXTS = '|'.join(sorted(MEDIA_DELIVERY_EXTS, key=len, reverse=True))
_MEDIA_ANCHORED = rf"(?:~/|/|[A-Za-z]:[/\\])\S+?(?:[^\S\n]+\S+?)*?\.(?:{_MEDIA_EXTS})(?=[\s`\"'*_,;:)\]}}]|MEDIA:|$)"
_MEDIA_TAG = re.compile(r'MEDIA:[ \t]*(?P<path>`[^`\n]+`|"[^"\n]+"|\'[^\'\n]+\'|' + _MEDIA_ANCHORED + r'|[^\s`"]+)')


def plausible_media_path(value):
    return '/' in value or '\\' in value or re.search(r'\.[^.]', value) is not None


def media_candidates(text):
    """Desktop's quoted, extension-anchored, then whitespace-bounded grammar."""
    for match in _MEDIA_TAG.finditer(text):
        value = match.group('path').strip()
        quoted = value[0] in '\"\'`' and value[-1] == value[0]
        if quoted:
            value = value[1:-1]
        else:
            value = value.rstrip('`"')
            while value and value[-1] in '.,;:!?' and plausible_media_path(value[:-1]):
                value = value[:-1]
        if plausible_media_path(value):
            yield match, value


def fenced_lines(text):
    """Offsets of lines inside (or opening/closing) a ``` or ~~~ fence."""
    fenced = set(); fence = None
    offset = 0
    for line in text.splitlines(keepends=True):
        marker = re.match(r'^[ \t]{0,3}(`{3,}|~{3,})', line)
        if fence:
            fenced.add(offset)
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = None
        elif marker:
            fence = marker[1]; fenced.add(offset)
        offset += len(line)
    return fenced


def references(text, assistant=False):
    if not isinstance(text,str): return
    text=text[:MAX_STRING]
    # Fenced examples remain searchable references, never assistant deliveries.
    fenced = fenced_lines(text)
    code_spans = iter(re.finditer(r'(?<!`)(`+)(?!`)(.*?)\1(?!`)', text, re.DOTALL))
    span = next(code_spans, None)
    for match, value in media_candidates(text):
        while span is not None and span.end() <= match.start():
            span = next(code_spans, None)
        in_code = span is not None and span.start() <= match.start() < span.end()
        start = text.rfind('\n', 0, match.start()) + 1
        end = text.find('\n', match.end())
        if end < 0: end = len(text)
        standalone = not text[start:match.start()].strip() and not text[match.end():end].strip()
        action = 'delivered' if not assistant or (standalone and start not in fenced and not in_code) else 'referenced'
        yield value, action
    for m in re.finditer(r'!?\[[^\]]*\]\(([^)\n]+)\)',text):
        value=m.group(1).strip().strip('<>')
        if not value.startswith(('http:','https:')): yield value,'referenced'


# Desktop's artifact-utils.ts CREATION_CUE_RE, plus the screenshot/capture wording
# browser and QA tools print. A bare path counts as made only when its own line
# says so before it ("Saved to /x/report.pdf", "Screenshot path: /x/a.png").
CREATION_CUE=re.compile(r'\b(?:creat(?:e|ed|es|ing)|wr(?:ote|itten)|sav(?:e|ed|es|ing)|generat(?:e|ed|es|ing)'
                        r'|export(?:ed|s|ing)?|render(?:ed|s|ing)?|produc(?:e|ed|es|ing)|screenshots?|captur(?:e|ed|es|ing))\b',re.IGNORECASE)
# Desktop's FILE_EXT_RE (archives aside) plus the native reader's raster types.
ARTIFACT_PATH_EXTS='png jpg jpeg gif webp bmp tiff heic svg pdf html htm md csv tsv txt json xlsx xls docx doc pptx ppt mp4 mov webm mkv avi mp3 wav m4a ogg opus flac'.split()
# An uncued path in the assistant's own visible prose delivers these on its own.
SHOWN_EXTS={'png','jpg','jpeg','gif','webp','bmp','tiff','heic','svg','pdf'}
_PATH_EXT='|'.join(sorted(ARTIFACT_PATH_EXTS,key=len,reverse=True))
# Absolute local paths only: a quoted/backticked one may hold spaces, a bare one
# may not. Never the tail of a URL, a relative path or a MEDIA: tag (own grammar).
# The bare form is one greedy run (no backtracking), so a long run of path-like
# program output costs linear time; its extension is checked afterwards.
_ARTIFACT_PATH=re.compile(
    r'(?P<q>[`"\'])(?P<quoted>/[^`"\'\n\x00]{1,4000}?\.(?:'+_PATH_EXT+r'))(?P=q)'
    r'|(?<![\w/.:~\\-])(?P<bare>/[^\s`"\'<>()\[\]{}|*\x00]+)',re.IGNORECASE)
_PATH_END=re.compile(r'\.(?:'+_PATH_EXT+r')$',re.IGNORECASE)
# Literal-led prefilter: most tool output names no artifact extension at all.
_HAS_PATH_EXT=re.compile(r'\.(?:'+_PATH_EXT+r')\b',re.IGNORECASE)
# Desktop's STRONG_TOOL_ARTIFACT_KEY_RE (excluding files_modified, which edit tools return):
# a key that names a created/result file outright.
STRONG_ARTIFACT_KEYS=re.compile(r'^(?:artifact_(?:file|image|path)|files?_(?:created|written)|generated_(?:file|image|path)'
                                r'|output_(?:file|path)|result_(?:file|path)|saved_to|screenshot_path)$',re.IGNORECASE)
# Readers that run the agent's own code or carry a delegate's report: their output
# is free text, so only a creation-cued line (never a MEDIA echo) names a made file.
CUE_READERS={'terminal','execute_code','browser_exec','process','process_manage','delegate_task'}
MAX_PATH_CANDIDATES=64


def artifact_paths(text, *, skip_fenced=False):
    """(path, cued) for absolute artifact paths in one string, bounded per string."""
    if not isinstance(text,str) or '/' not in text: return
    text=text[:MAX_STRING]
    if not _HAS_PATH_EXT.search(text): return
    fenced=fenced_lines(text) if skip_fenced else ()
    newlines=None; count=0; seen=0
    for match in _ARTIFACT_PATH.finditer(text):
        value=match.group('quoted')
        if value is None:
            value=match.group('bare').rstrip('.,;:!?')
            if len(value)>4096 or not _PATH_END.search(value): continue
        seen+=1
        if count>=MAX_PATH_CANDIDATES or seen>4*MAX_PATH_CANDIDATES: return
        if newlines is None: newlines=[m.start() for m in re.finditer('\n',text)]
        before=bisect.bisect_left(newlines,match.start())
        line=newlines[before-1]+1 if before else 0
        if line in fenced: continue
        # The cue sits beside its path; a bounded window keeps one long line linear.
        prefix=text[max(line,match.start()-512):match.start()]
        if re.search(r'MEDIA:[ \t]*$',prefix): continue
        count+=1
        yield value, CREATION_CUE.search(prefix) is not None


def assistant_artifacts(text):
    """The assistant's visible prose: a cued path was made; an uncued image/PDF is shown."""
    for value,cued in artifact_paths(text,skip_fenced=True):
        if cued: yield value,'created'
        elif value.rsplit('.',1)[-1].lower() in SHOWN_EXTS: yield value,'delivered'


def tool_artifacts(key,text):
    """A non-reading tool's own report: cued lines, or a strong result key holding one path."""
    if isinstance(key,str) and STRONG_ARTIFACT_KEYS.match(key) and isinstance(text,str) and text.startswith('/') and '\n' not in text:
        yield text.strip()
        return
    for value,cued in artifact_paths(text):
        if cued: yield value


def card_outcome(result):
    """A card the server accepted ({"ok": true}) put its files in front of the owner."""
    if result is None: return 'pending'
    body=unwrap(result.get('content'))
    if isinstance(body,dict) and (body.get('error') or body.get('ok') is False): return 'write_failed'
    return 'delivered' if isinstance(body,dict) and body.get('ok') is True else 'pending'


def card_paths(card):
    """Local files a show_card call presented (gallery, document, compose, table)."""
    if not isinstance(card,dict): return []
    try:
        from tools.cards.validate import card_files
        found=card_files(card)
    except (ImportError,TypeError,AttributeError,ValueError):
        return []
    return [value for _field,value in found[:MAX_NODES] if isinstance(value,str) and value.startswith('/')]


def delegate_child(session):
    """Delegate children often inherit the parent's surface as `source`; the index
    also reads the `_delegate_from` marker Hermes writes into model_config."""
    return bool(session.get('parent_session_id') and (session.get('source') in {'subagent','delegate'} or session.get('delegate_child')))


def earliest(*rows):
    """An artifact version's place in message order is its first appearance."""
    return min((r['artifact_first_seen'] for r in rows if r.get('artifact_first_seen')),default=None)


def locator(value,session,workspaces,aliases=None):
    if not isinstance(value,str) or len(value)>4096: return None
    if value.startswith('https://'):
        try:
            u=urlsplit(value); host=u.hostname
            if not host or u.username or u.password or host.lower()=='localhost' or host.lower().endswith(('.localhost','.local')): return None
            try:
                if not ipaddress.ip_address(host).is_global: return None
            except ValueError: pass
        except ValueError: return None
        # No server fetch/proxy. Query is retained for explicit owner open only.
        return {'kind':'remote_media','url':value,'workspace_id':None,'relative_path':None,'display_name':PurePosixPath(u.path).name or host}
    if '://' in value or '\x00' in value or value.lower().startswith(('data:', 'javascript:', 'mailto:', 'blob:', 'about:', 'file:')) or re.match(r'^[A-Za-z]:[\\/]',value): return None
    path=PurePosixPath(value)
    if not path.is_absolute():
        cwd=session.get('cwd')
        if not cwd: return None
        path=PurePosixPath(cwd)/path
    aliases = workspace_aliases(workspaces) if aliases is None else aliases
    for old, current in aliases.items():
        try: relative = path.relative_to(PurePosixPath(old))
        except ValueError: continue
        path = PurePosixPath(current) / relative
        break
    for ws in sorted(workspaces,key=lambda w:len(w['root_path']),reverse=True):
        try: rel=str(path.relative_to(PurePosixPath(ws['root_path'])))
        except ValueError: continue
        try: parts(rel,True)
        except HTTPException: return None
        if not suffix_allowed(ws,rel): return None
        return {'kind':'file','workspace_id':ws['id'],'relative_path':rel,'display_name':path.name}
    return None


def project(profile,session,messages,workspaces,status=None,reference_limit=MAX_REFERENCES,*,index_evidence=False):
    from plugins.cloudseed_mobile.links_index import project_attachments, author_fields
    status={} if status is None else status
    rows={}; results={m.get('tool_call_id'):m for m in messages if m.get('role')=='tool' and isinstance(m.get('tool_call_id'),str) and m.get('tool_call_id') and m.get('active',1)!=0}
    seen=set(); count=0; ranks={}
    aliases=workspace_aliases(workspaces)
    roots={w['id']:w['root_path'] for w in workspaces}
    generated_ids={w['id'] for w in workspaces if w.get('generated')}
    availability={}
    dimensions={}
    subagent=delegate_child(session)
    message_order={id(m):i for i,m in enumerate(messages)}
    # A compressed continuation keeps its chat's artifacts (KTD10); the index
    # supplies the compression-lineage root, a bare projection uses the session.
    lineage_root=session.get('lineage_root') or session['id']
    def probe(rid,loc):
        if rid not in availability:
            try:
                fd=open_beneath(roots[loc['workspace_id']],loc['relative_path'],reveal=True)
            except (OSError,HTTPException): availability[rid]='unavailable'
            else:
                try:
                    display_type=mimetypes.guess_type(loc['display_name'])[0]
                    if is_image(loc['display_name'], display_type):
                        dims = probe_fd_dimensions(fd)
                        if dims is not None:
                            dimensions[rid] = dims
                finally:
                    os.close(fd)
                availability[rid]='available'
        return availability[rid]
    def add(value,action,message,provenance,inline=None,artifact=None,existing_only=False):
        nonlocal count
        if reference_limit is not None and count>=reference_limit:
            status['partial']=True; return
        loc=locator(value,session,workspaces,aliases) if inline is None else {'kind':'inline_content','workspace_id':None,'relative_path':None,'display_name':value,'inline_content':inline,'version_hash':digest(inline)}
        if not loc: return
        identity=[profile,loc.get('workspace_id'),loc.get('relative_path') or loc.get('url') or [session['id'],loc.get('version_hash')]]
        rid=digest(identity)
        # A path cut out of prose or program output is evidence only for a file that
        # is a regular, contained, no-follow file right now (open_beneath).
        if existing_only and (loc['kind']!='file' or probe(rid,loc)!='available'): return
        mid=str(message.get('message_uid') or message.get('id'))
        occurrence_id=digest([profile,message.get('message_uid') or [session['id'],mid],rid,action])
        if occurrence_id in seen: return
        seen.add(occurrence_id); count+=1
        time=message.get('timestamp')
        if not isinstance(time,(float,int)) or not math.isfinite(time): time=None
        author=author_fields(profile,message) if index_evidence else {}
        occurrence={'id':occurrence_id,'stored_session_id':session['id'],'message_id':mid,'observed_at':time,'action':action,'outcome':action,'provenance':provenance,'source_chat_title':(session.get('title') or '')[:512],**author}
        row={'schema_version':SCHEMA_VERSION,'id':rid,'profile':profile,**loc,'stored_session_id':session['id'],'message_id':mid,'observed_at':time,'action':action,'outcome':action,'provenance':provenance,'source_chat_title':(session.get('title') or '')[:512],'display_type':mimetypes.guess_type(loc['display_name'])[0] or 'application/octet-stream','occurrences':[],**author}
        if subagent: row['subagent']=True
        if loc.get('workspace_id') in generated_ids:
            row['generated']=True
        if artifact:
            slug=artifact_slug(artifact['kind'],artifact['language'],artifact['title'])
            seq=message['id'] if isinstance(message.get('id'),int) else message_order.get(id(message),0)
            row.update(artifact_key=digest(['artifact',profile,lineage_root,slug]),artifact_kind=artifact['kind'],
                       artifact_title=artifact['title'],artifact_slug=slug,artifact_first_seen=[time or 0,seq,artifact['ordinal'],mid],
                       byte_size=len(inline.encode('utf-8','surrogatepass')))
        if loc['kind']=='file':
            row['availability']=probe(rid,loc)
            if rid in dimensions:
                row['width'], row['height'] = dimensions[rid]
        existing=rows.get(rid)
        rank=(action in {'created','edited','delivered'},time is not None,time or 0,message_order.get(id(message),0))
        if existing:
            history=existing['occurrences']
            first=earliest(existing,row)
            if rank>=ranks[rid]:
                row['occurrences']=history; rows[rid]=row; ranks[rid]=rank
            else: row=existing
            if first: row['artifact_first_seen']=first
        else: rows[rid]=row; ranks[rid]=rank
        row['occurrences'].append(occurrence)
        if loc['kind']=='file':
            low=loc['relative_path'].lower().split('/')
            row['private']=any(low[i:i+2] in (['outputs','private'],['evidence','private']) for i in range(len(low)))
    project_attachments(messages,add,status,enabled=index_evidence)
    for m in messages:
        if m.get('active',1)==0 or m.get('display_kind') in ({'reasoning','thinking','scratchpad'} if index_evidence else {'reasoning','scratchpad'}): continue
        if m.get('role')=='assistant':
            content=m.get('content') or ''
            for _,text in strings(content,status):
                text=visible(text)
                for value,action in references(text, assistant=True): add(value,action,m,'assistant_reference')
                for value,action in assistant_artifacts(text): add(value,action,m,'assistant_path',existing_only=True)
                for ordinal,(language,body) in enumerate(fences(text)):
                    artifact=detect_artifact(language,body)
                    if artifact: add(artifact_display_name(artifact),'delivered',m,'assistant_fence',inline=body,artifact={**artifact,'ordinal':ordinal})
            calls=decode(m.get('tool_calls') or [])
            if not isinstance(calls,list): continue
            if len(calls)>MAX_NODES: status['partial']=True
            for call in calls[:MAX_NODES]:
                if not isinstance(call,dict): continue
                function=call.get('function',call)
                if not isinstance(function,dict) or not isinstance(function.get('name',''),str):
                    status['partial']=True; continue
                name=function.get('name','').split('__')[-1].rsplit('.',1)[-1]
                args=decode(function.get('arguments',{}))
                call_id=call.get('id')
                if name=='show_card':
                    result=results.get(call_id) if isinstance(call_id,str) else None
                    for value in card_paths(args): add(value,card_outcome(result),result or m,'tool:show_card')
                    continue
                action=MUTATIONS.get(name)
                if not action or not isinstance(args,dict): continue
                result=results.get(call_id) if isinstance(call_id,str) else None
                body=unwrap(result.get('content')) if result else None
                if result is None: outcome='pending'
                elif isinstance(body,dict) and (body.get('error') or body.get('success') is False or body.get('verified') is False): outcome='write_failed'
                elif action=='read': outcome='read'
                elif isinstance(body,dict) and (body.get('success') is True or body.get('verified') is True or 'bytes_written' in body): outcome=action
                else: outcome='pending'
                value=args.get('path') or args.get('file_path') or args.get('source')
                if value: add(value,outcome,result or m,'tool:'+name)
                destination=args.get('destination') or args.get('new_path')
                if destination: add(destination,outcome,result or m,'tool:'+name)
                if name.startswith(('delete','move')) and outcome==action and value:
                    loc=locator(value,session,workspaces,aliases)
                    if loc:
                        for row in rows.values():
                            if row.get('relative_path')==loc.get('relative_path') and row.get('workspace_id')==loc.get('workspace_id'): row['availability']='deleted'
        elif m.get('role')=='tool':
            project_tool_result(m,add,status)
    return list(rows.values())


def project_tool_result(m,add,status):
    """One saved tool result: structured artifacts, MEDIA, producer keys and cued paths."""
    name=(m.get('tool_name') or '').split('__')[-1].rsplit('.',1)[-1]
    body=unwrap(m.get('content'))
    if isinstance(body,dict) and (body.get('error') or body.get('success') is False or body.get('verified') is False): return
    if isinstance(body,dict) and isinstance(body.get('artifacts'),list):
        for entry in body['artifacts'][:MAX_NODES]:
            if isinstance(entry,str):
                add(entry,'created',m,'tool_artifact')
            elif isinstance(entry,dict):
                val=entry.get('path') or entry.get('file_path') or entry.get('output_path') or entry.get('url')
                if isinstance(val,str):
                    add(val,'created',m,'tool_artifact')
    # Mutation tools (patch/write_file/edit/move/delete/read_file) already emit their
    # exact action from the tool call; never re-classify their result payload as created.
    cues=bool(name) and name not in MUTATIONS and (name not in CONTENT_READERS or name in CUE_READERS)
    for key,text in strings(body,status):
        for value,action in references(text, assistant=True):
            action='referenced' if not name or name in CONTENT_READERS else action
            add(value,action,m,'tool_media')
        if name in PRODUCERS and key in OUTPUT_KEYS: add(text,'created',m,'producer:'+name)
        if cues:
            for value in tool_artifacts(key,text): add(value,'created',m,'tool_path:'+name,existing_only=True)
