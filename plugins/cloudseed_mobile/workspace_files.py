"""Profile grants and descriptor-relative read-only file transport (Linux/POSIX).

Never hand a pathname to FileResponse: a checked path can be replaced before
Starlette opens it. Retain the checked descriptor through streaming instead.
"""
import base64
from collections import OrderedDict
import copy
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
from urllib.parse import unquote

from fastapi import HTTPException
from fastapi.responses import Response, StreamingResponse
from hermes_cli.config import load_config, read_raw_config_readonly
from hermes_constants import get_hermes_home, get_default_hermes_root
from sqlite_support import read_only_db_uri
from plugins.cloudseed_mobile.image_probe import (
    ImageHeaderInfo, MAX_PROBE_READ_BYTES, avg_color_from_bytes, compute_avg_color,
    get_cached_meta, info_from_dict, info_to_dict, is_raster_image_path, meta_headers,
    probe_fd, probe_fd_dimensions, remember_meta,
)
from plugins.cloudseed_mobile.scope import profile_id

PREVIEW_BYTES = 512 * 1024
THUMB_MAX_SOURCE_BYTES = 32 * 1024 * 1024
THUMB_MAX_PIXELS = 100_000_000
THUMB_MIN_WIDTH = 64
THUMB_MAX_WIDTH = 1440
THUMB_CACHE_MAX_BYTES = 200 * 1024 * 1024
THUMB_CACHE_MAX_FILES = 3000
MAX_ENTRIES = 5000
MAX_DEPTH = 6
SCAN_SECONDS = 0.25
DENIED = {'mcp-tokens','pairing','google_token.json','google_oauth_pending.json','google_oauth.json','webhook_subscriptions.json','bws_cache.json','bws_cache.enc.json','.anthropic_oauth.json','auth.lock','.hg','.svn','.cache','.next','.turbo','build','dist','target','.ssh','.aws','.azure','.gnupg','.config','.hermes','credentials','secrets','sessions','profiles','state.db','projects.db','auth.json','auth.sqlite','credential_store.json','config.yaml','.git','node_modules','__pycache__','.venv','venv'}
# Left out of browsing as clutter, not as secrets: a finished picture, video or document in one still opens by name.
OUTPUT_DIRS = {'build','dist','target'}


def check_profile(profile):
    if profile != profile_id():
        raise HTTPException(403, 'Profile not found')


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def in_private(names):
    low=[n.lower() for n in names]
    return any(low[i:i+2] in (['outputs','private'],['evidence','private']) for i in range(len(low)))


def parts(path, reveal=False, named_file=False):
    if not isinstance(path,str) or len(path)>4096 or '\x00' in path or '\\' in path or path.startswith('/'):
        raise HTTPException(400,'Invalid relative path')
    decoded = path
    for _ in range(3):
        decoded = unquote(decoded)
    if decoded != path:
        raise HTTPException(400,'Encoded paths are not accepted')
    pp = path.split('/') if path else []
    if any(p in ('','.', '..') for p in pp):
        raise HTTPException(400,'Invalid relative path')
    low = [p.lower() for p in pp]
    denied = DENIED - OUTPUT_DIRS if named_file and Path(path).suffix.lower() in ARTIFACT_SUFFIXES else DENIED
    if any(p in denied or p.startswith('.env') or p.startswith('state.db-') or p.endswith(('.pem','.key','.p12','.pfx')) or 'credential' in p or p.startswith('auth.') for p in low):
        raise HTTPException(403,'Sensitive path denied')
    if not reveal and in_private(low):
        raise HTTPException(403,'Explicit private reveal required')
    return pp


def open_absolute_directory(path):
    path = Path(path)
    if not path.is_absolute() or path == Path('/'):
        raise HTTPException(403,'Unsafe workspace root')
    fd = os.open('/',os.O_RDONLY|os.O_DIRECTORY)
    try:
        for p in path.parts[1:]:
            new = os.open(p,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
            os.close(fd); fd = new
        return fd
    except BaseException:
        os.close(fd); raise


def safe_root(path):
    p = Path(path).absolute()
    # Registered workspaces cannot grant the profile store or its descendants.
    root = get_default_hermes_root().absolute()
    if p == Path('/') or p == Path.home() or p == root or p.is_relative_to(root):
        return False
    try:
        parts(str(p).lstrip('/'),True)
        fd = open_absolute_directory(p); os.close(fd)
        return True
    except (OSError,HTTPException):
        return False


_WORKSPACES_CACHE_MAX = 64
_WORKSPACES_CACHE_TTL_S = 2.0
_WORKSPACES_CACHE_LOCK = threading.Lock()
_WORKSPACES_CACHE: OrderedDict = OrderedDict()


def _stat_key(path: Path):
    try:
        st = os.lstat(path)
        return (stat.S_ISDIR(st.st_mode), stat.S_ISLNK(st.st_mode), st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def invalidate_workspaces_cache(profile=None, home=None):
    target_home = str(Path(home).absolute()) if home is not None else None
    with _WORKSPACES_CACHE_LOCK:
        if profile is None and target_home is None:
            _WORKSPACES_CACHE.clear()
            return
        for k in [key for key in _WORKSPACES_CACHE
                  if (target_home is None or key[0] == target_home)
                  and (profile is None or key[1] == profile)]:
            _WORKSPACES_CACHE.pop(k, None)


def workspaces(profile, include_generation=False):
    check_profile(profile)
    home = get_hermes_home()
    path = home/'projects.db'
    if path.is_symlink(): raise HTTPException(403,'Profile store symlink denied')
    home_abs = str(home.absolute())
    cache_key = (
        home_abs,
        profile,
        bool(include_generation),
        _stat_key(path),
        _stat_key(home/'projects.db-wal'),
        _stat_key(home/'config.yaml'),
        _stat_key(home/'cache/generated/images'),
        _stat_key(home/'cache/generated'),
        _stat_key(home/'attachments'),
        _stat_key(home/'artifacts'),
    )
    now = time.monotonic()
    with _WORKSPACES_CACHE_LOCK:
        cached = _WORKSPACES_CACHE.get(cache_key)
        if cached is not None:
            payload, cached_at, parent_dir, parent_stat = cached
            if (now - cached_at < _WORKSPACES_CACHE_TTL_S
                    and (parent_dir is None or _stat_key(Path(parent_dir)) == parent_stat)):
                _WORKSPACES_CACHE.move_to_end(cache_key)
                return copy.deepcopy(payload)
            _WORKSPACES_CACHE.pop(cache_key, None)

    cfg = load_config()
    roots = {}
    if path.is_file():
        db = sqlite3.connect(read_only_db_uri(path),uri=True,timeout=0.25)
        try:
            for row in db.execute('SELECT p.name,f.path FROM projects p JOIN project_folders f ON f.project_id=p.id WHERE p.archived=0 LIMIT 1000'):
                roots[row[1]] = row[0]
        finally:
            db.close()
    if include_generation:
        for gpath in cfg.get('cloudseed_mobile',{}).get('generation_roots',[])[:100]:
            roots[gpath]=Path(gpath).name
    raw=read_raw_config_readonly()
    raw_cwd=raw.get('default_cwd') or raw.get('terminal',{}).get('cwd')
    cwd=(cfg.get('default_cwd') or cfg.get('terminal',{}).get('cwd')) if raw_cwd and raw_cwd not in {'.','auto','cwd'} else None
    parent = cfg.get('cloudseed_mobile',{}).get('workspace_root')
    if not parent:
        candidates = [Path(p).parent for p in roots if Path(p).parent.name == 'hermes-workspaces']
        if cwd:
            cp = Path(cwd).expanduser()
            if cp.name == 'hermes-workspaces': candidates.append(cp)
            elif cp.parent.name == 'hermes-workspaces': candidates.append(cp.parent)
            else: roots.setdefault(str(cp),cp.name)
        parent = str(candidates[0]) if candidates else None
    if parent:
        try:
            fd = open_absolute_directory(parent)
            try:
                with os.scandir(fd) as entries:
                    for i,e in enumerate(entries):
                        if i>=1000: break
                        if e.is_dir(follow_symlinks=False):
                            roots.setdefault(str(Path(parent)/e.name),e.name)
            finally: os.close(fd)
        except (OSError,HTTPException):
            pass
    items=[]
    for rpath,name in roots.items():
        if not safe_root(rpath): continue
        root = Path(rpath).absolute()
        quick={}
        fd=open_absolute_directory(root)
        try:
            for key,rel in {'outputs':'outputs','plans':'docs/plans','reports':'docs/reports'}.items():
                try:
                    child=open_beneath(root,rel,True,directory=True); os.close(child); quick[key]=True
                except (OSError,HTTPException): quick[key]=False
        finally: os.close(fd)
        items.append({'id':digest([home_abs,profile,str(root)]),'name':name,'root_path':str(root),'quick_folders':quick})
    items.extend(generated_workspace(home,profile))
    result = {'items':sorted(items,key=lambda x:(x['name'],x['id'])),'partial':len(roots)>=1000}
    parent_stat = _stat_key(Path(parent)) if parent else None
    with _WORKSPACES_CACHE_LOCK:
        _WORKSPACES_CACHE[cache_key] = (copy.deepcopy(result), time.monotonic(), parent, parent_stat)
        _WORKSPACES_CACHE.move_to_end(cache_key)
        while len(_WORKSPACES_CACHE) > _WORKSPACES_CACHE_MAX:
            _WORKSPACES_CACHE.popitem(last=False)
    return result


# Profile-owned synthetic roots that bypass the registered-root denial of the profile
# store. Each is one fixed leaf (no configured path can name another). ``suffixes``
# None serves any file the DENIED/private floor allows: generated images and the
# owner's own uploads (the media route already serves every attachment). The other
# roots also hold agent receipts and scripts (`*-oauth-*-proof.json`, `*.py`), so
# they serve only artifact types.
ARTIFACT_SUFFIXES = frozenset(
    '.png .jpg .jpeg .gif .webp .heic .bmp .tiff .tif .ico .svg .pdf .html .htm .md .csv '
    '.docx .xlsx .pptx .mp4 .mov .webm .mp3 .wav .m4a .ogg .opus .flac'.split())
MAX_GENERATED_SUBDIRS = 32


def _synthetic_roots(home):
    home = home.absolute()
    yield 'cache/generated/images', 'Generated', None
    yield 'attachments', 'Attachments', None
    yield 'artifacts', 'Artifacts', ARTIFACT_SUFFIXES
    # Other generators write sibling folders (`cache/generated/<job>`); a symlinked
    # or missing parent grants nothing.
    try:
        fd = open_absolute_directory(home / 'cache/generated')
    except (OSError, HTTPException):
        return
    try:
        with os.scandir(fd) as entries:
            names = sorted(e.name for e in entries if e.name != 'images' and e.is_dir(follow_symlinks=False))
    finally:
        os.close(fd)
    for name in names[:MAX_GENERATED_SUBDIRS]:
        try: parts(name, True)
        except HTTPException: continue
        yield 'cache/generated/' + name, 'Generated · ' + name, ARTIFACT_SUFFIXES


def generated_workspace(home,profile):
    # Only these synthetic, profile-bound leaves can bypass registered-root denial.
    # Discovery is read-only; a missing or symlinked tree grants nothing.
    items = []
    for relative, name, suffixes in _synthetic_roots(home):
        root = home.absolute() / relative
        try:
            fd = open_absolute_directory(root)
        except (OSError, HTTPException):
            continue
        os.close(fd)
        item = {'id':digest([str(home.absolute()),profile,str(root)]),
                'name':name,'root_path':str(root),'generated':True,'quick_folders':{}}
        if suffixes is not None:
            item['artifact_only'] = True
        items.append(item)
    return items


def suffix_allowed(item, path):
    """An artifact-only synthetic root serves (and indexes) artifact types only."""
    return not (item or {}).get('artifact_only') or Path(path or '').suffix.lower() in ARTIFACT_SUFFIXES


def artifact_only_root(root):
    """Same predicate from a resolved root: registered roots never live under the profile
    store (safe_root), so only the synthetic artifact leaves can match."""
    home = get_hermes_home().absolute()
    root = Path(root).absolute()
    return root == home / 'artifacts' or (root.parent == home / 'cache/generated' and root.name != 'images')


def workspace_aliases(workspaces):
    """Only direct parent links to already-granted sibling roots are aliases."""
    granted = {Path(w['root_path']) for w in workspaces if not w.get('generated')}
    aliases = {}
    for parent in {root.parent for root in granted}:
        try:
            fd = open_absolute_directory(parent)
        except (OSError, HTTPException):
            continue
        try:
            with os.scandir(fd) as entries:
                for entry in entries:
                    if not entry.is_symlink(): continue
                    try:
                        target = Path(os.readlink(entry.name, dir_fd=fd))
                    except OSError:
                        continue
                    target = Path(os.path.abspath(parent / target))
                    if target.parent == parent and target in granted:
                        aliases[str(parent / entry.name)] = str(target)
        finally:
            os.close(fd)
    return aliases


def workspace(profile,wid,generation=False):
    for item in workspaces(profile, generation)['items']:
        if item['id']==wid: return Path(item['root_path'])
    raise HTTPException(404,'Workspace not found')


def open_beneath(root,path,reveal=False,directory=False,named_file=False):
    pp=parts(path,reveal,named_file)
    if not pp and not directory: raise HTTPException(400,'File path required')
    fd=open_absolute_directory(root)
    try:
        for i,p in enumerate(pp):
            flags=os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK
            if i<len(pp)-1 or directory: flags|=os.O_DIRECTORY
            new=os.open(p,flags,dir_fd=fd)
            os.close(fd); fd=new
        mode=os.fstat(fd).st_mode
        if not (stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)):
            raise HTTPException(403,'Regular file required')
        return fd
    except BaseException:
        os.close(fd); raise


def file_open(profile,wid,path,reveal=False,generation=False):
    root=workspace(profile,wid,generation)
    if not suffix_allowed({'artifact_only':artifact_only_root(root)},path): raise HTTPException(403,'Artifact type required')
    try:
        return open_beneath(root,path,reveal,named_file=True)
    except FileNotFoundError: raise HTTPException(404,'File not found') from None
    except OSError: raise HTTPException(403,'File access denied') from None


def read_file(profile,wid,path,reveal=False,generation=False):
    fd=file_open(profile,wid,path,reveal,generation)
    with os.fdopen(fd,'rb') as f:
        size=os.fstat(f.fileno()).st_size
        data=f.read(PREVIEW_BYTES)
    mime=mimetypes.guess_type(path)[0] or 'application/octet-stream'
    try: text=data.decode('utf-8'); binary=b'\x00' in data
    except UnicodeDecodeError: text=data.decode('utf-8',errors='replace'); binary=True
    return {'path':path,'text':None if binary else text,'binary':binary,'truncated':size>len(data),'byteSize':size,'mime':mime}


def media_open(profile,path):
    """Native attachments, accepted Paper card files and workspace media, without granting the profile/config tree."""
    check_profile(profile)
    target=Path(path)
    if not target.is_absolute(): raise HTTPException(400,'Absolute media path required')
    home=get_hermes_home().absolute()
    allowed={'.png','.jpg','.jpeg','.gif','.webp','.bmp','.svg','.mp3','.wav','.ogg','.opus','.flac','.m4a','.mp4','.mov','.webm','.pdf'}
    for name in ('images','screenshots','cache','attachments','audio_cache','image_cache',
                 'video_cache','document_cache','browser_screenshots'):
        root=home/name
        try: relative=str(target.relative_to(root))
        except ValueError: continue
        if name!='attachments' and target.suffix.lower() not in allowed:
            raise HTTPException(403,'Unsupported native media path')
        try: return open_beneath(root,relative)
        except FileNotFoundError: raise HTTPException(404,'File not found') from None
        except OSError: raise HTTPException(403,'File access denied') from None
    # A Paper card's own files: show_card granted exactly these resolved paths when it accepted the card, and
    # each open re-runs its validator's predicate without following a symlink. No root is opened to the route.
    from tools.cards.file_grants import open_granted_file
    try: fd=open_granted_file(str(target),home=home)
    except FileNotFoundError: raise HTTPException(404,'File not found') from None
    except OSError: raise HTTPException(403,'File access denied') from None
    if fd is not None: return fd
    # A chat can show media from a workspace other than its own. The app then only has the absolute path, so
    # match it to a workspace this profile can already browse and open it by that route's own rules.
    # The private check reads the whole path here: a workspace registered inside ``outputs`` would hide half of it.
    if target.suffix.lower() in allowed and not in_private(target.parts):
        for item in sorted(workspaces(profile)['items'],key=lambda w:len(w['root_path']),reverse=True):
            if target.is_relative_to(item['root_path']):
                return file_open(profile,item['id'],str(target.relative_to(item['root_path'])))
    raise HTTPException(403,'Path outside profile media roots')


def _etag_matches(if_none_match, etag):
    if not if_none_match:
        return False
    for raw_tag in if_none_match.split(','):
        tag = raw_tag.strip()
        if tag == '*' or tag == etag or (tag.startswith('W/') and tag[2:] == etag):
            return True
    return False


def transport(profile,wid,path,reveal=False,range_header=None,head=False,stream=False,generation=False,media=False,if_none_match=None):
    fd=media_open(profile,path) if media else file_open(profile,wid,path,reveal,generation)
    st=os.fstat(fd)
    size=st.st_size
    mime=mimetypes.guess_type(path)[0] or 'application/octet-stream'
    if stream and not mime.startswith(('audio/','video/')):
        os.close(fd); raise HTTPException(415,'Audio or video required')
    etag='"' + hashlib.sha256(f'{st.st_dev}|{st.st_ino}|{st.st_mtime_ns}|{st.st_size}'.encode()).hexdigest()[:32] + '"'
    cache_control='private, max-age=0, must-revalidate'
    headers={'Accept-Ranges':'bytes','X-Content-Type-Options':'nosniff','Cache-Control':cache_control,'ETag':etag}
    is_raster = (not stream) and is_raster_image_path(path, mime)
    if not range_header and _etag_matches(if_none_match, etag):
        cached_info = get_cached_meta(st) if is_raster else None
        extra_304 = meta_headers(cached_info) if isinstance(cached_info, ImageHeaderInfo) else {}
        os.close(fd)
        return Response(status_code=304,headers={'ETag':etag,'Cache-Control':cache_control,'X-Content-Type-Options':'nosniff',**extra_304})
    if is_raster:
        headers.update(meta_headers(probe_fd(fd, st)))
    start,end,status=0,size-1,200
    if range_header:
        match=re.fullmatch(r'bytes=(\d*)-(\d*)',range_header)
        try:
            if not match or not any(match.groups()): raise ValueError()
            a,b=match.groups()
            if a: start=int(a); end=min(int(b),size-1) if b else size-1
            else: start=max(0,size-int(b))
            if start>end or start>=size or size==0: raise ValueError()
        except ValueError:
            os.close(fd)
            return Response(status_code=416,headers={**headers,'Content-Range':f'bytes */{size}'})
        status=206; headers['Content-Range']=f'bytes {start}-{end}/{size}'
    length=max(0,end-start+1)
    headers['Content-Length']=str(length)
    if not stream:
        name=Path(path).name.replace('"','_').replace('\r','_').replace('\n','_')
        from urllib.parse import quote
        headers['Content-Disposition']="attachment; filename*=UTF-8''"+quote(name)
    if head:
        os.close(fd); return Response(status_code=status,headers=headers,media_type=mime)
    def chunks():
        with os.fdopen(fd,'rb') as f:
            f.seek(start); remaining=length
            while remaining:
                chunk=f.read(min(65536,remaining))
                if not chunk: break
                remaining-=len(chunk); yield chunk
    return StreamingResponse(chunks(),status_code=status,headers=headers,media_type=mime)




def _thumb_cache_dir():
    return get_hermes_home() / 'cache' / 'mobile_thumbs'


def _prune_thumb_cache(cache_dir: Path) -> None:
    """Best-effort LRU trim when the disk thumbnail cache exceeds its soft budget."""
    try:
        entries = []
        sidecars = []
        total = 0
        for p in cache_dir.rglob('*'):
            if not p.is_file() or p.name.endswith('.tmp'):
                continue
            if p.name.endswith('.meta.json'):
                sidecars.append(p)
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            total += st.st_size
            entries.append((st.st_mtime, st.st_size, p))
        if len(entries) > THUMB_CACHE_MAX_FILES or total > THUMB_CACHE_MAX_BYTES:
            entries.sort(key=lambda item: item[0])
            target_bytes = int(THUMB_CACHE_MAX_BYTES * 0.75)
            target_files = int(THUMB_CACHE_MAX_FILES * 0.75)
            count = len(entries)
            for _mtime, sz, p in entries:
                if count <= target_files and total <= target_bytes:
                    break
                try:
                    p.unlink(missing_ok=True)
                    total -= sz
                    count -= 1
                    if p.suffix in ('.webp', '.jpg'):
                        p.with_suffix('.meta.json').unlink(missing_ok=True)
                except OSError:
                    pass
        for meta in sidecars:
            stem = meta.name[:-len('.meta.json')]
            if not ((meta.parent / f'{stem}.webp').exists() or (meta.parent / f'{stem}.jpg').exists()):
                try:
                    meta.unlink(missing_ok=True)
                except OSError:
                    pass
    except OSError:
        pass


def _read_thumb_meta(meta_path: Path) -> ImageHeaderInfo | None:
    try:
        return info_from_dict(json.loads(meta_path.read_text(encoding='utf-8-sig')))
    except (OSError, ValueError, TypeError):
        return None


def _write_thumb_meta(meta_path: Path, info: ImageHeaderInfo) -> None:
    tmp_path = meta_path.parent / f'.{meta_path.name}.{os.getpid()}.{time.time_ns()}.tmp'
    try:
        tmp_fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(tmp_fd, 'wb') as handle:
                handle.write(json.dumps(info_to_dict(info), separators=(',', ':')).encode('utf-8'))
            os.replace(tmp_path, meta_path)
        except OSError:
            tmp_path.unlink(missing_ok=True)
    except OSError:
        pass


def thumbnail_transport(profile, wid, path, reveal=False, width=480, head=False, generation=False, media=False, if_none_match=None):
    """Descriptor-safe resized WebP/JPEG thumbnail with content-addressed disk cache."""
    if not isinstance(width, int) or isinstance(width, bool):
        raise HTTPException(400, 'Invalid thumbnail width')
    clamped_w = max(THUMB_MIN_WIDTH, min(THUMB_MAX_WIDTH, width))
    fd = media_open(profile, path) if media else file_open(profile, wid, path, reveal, generation)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
            raise HTTPException(415, 'Unsupported image for thumbnail')
        if st.st_size > THUMB_MAX_SOURCE_BYTES:
            raise HTTPException(413, 'Image too large for thumbnail')
        key_hex = hashlib.sha256(
            f'{profile}|{st.st_dev}|{st.st_ino}|{st.st_mtime_ns}|{st.st_size}|{clamped_w}'.encode()
        ).hexdigest()
        etag = f'"{key_hex[:32]}"'
        base_headers = {
            'ETag': etag,
            'Cache-Control': 'private, max-age=86400',
            'X-Content-Type-Options': 'nosniff',
        }
        cache_dir = _thumb_cache_dir()
        bucket = cache_dir / key_hex[:2]
        webp_path = bucket / f'{key_hex}.webp'
        jpg_path = bucket / f'{key_hex}.jpg'
        meta_path = bucket / f'{key_hex}.meta.json'
        if if_none_match and etag in {tag.strip() for tag in if_none_match.split(',')}:
            cached_info = get_cached_meta(st)
            if not isinstance(cached_info, ImageHeaderInfo):
                cached_info = _read_thumb_meta(meta_path)
            return Response(
                status_code=304,
                headers={**base_headers, 'X-Thumb-Cache': 'not-modified', **meta_headers(cached_info)},
            )

        for cached_path, media_type in ((webp_path, 'image/webp'), (jpg_path, 'image/jpeg')):
            try:
                data = cached_path.read_bytes()
            except OSError:
                continue
            cached_info = get_cached_meta(st)
            info = cached_info if isinstance(cached_info, ImageHeaderInfo) and cached_info.avg_color else None
            if info is None:
                info = _read_thumb_meta(meta_path)
            if info is None:
                header_info = probe_fd(fd, st)
                if header_info is not None:
                    avg = avg_color_from_bytes(data)
                    info = ImageHeaderInfo(
                        width=header_info.width, height=header_info.height,
                        has_alpha=header_info.has_alpha, frame_count=header_info.frame_count,
                        avg_color=avg, frames_probed=True,
                    )
                    _write_thumb_meta(meta_path, info)
            if info is not None:
                remember_meta(st, info)
            headers = {**base_headers, 'Content-Length': str(len(data)), 'X-Thumb-Cache': 'hit', **meta_headers(info)}
            if head:
                return Response(status_code=200, headers=headers, media_type=media_type)
            return Response(content=data, status_code=200, headers=headers, media_type=media_type)

        import io
        from PIL import Image, ImageOps, UnidentifiedImageError
        Image.MAX_IMAGE_PIXELS = THUMB_MAX_PIXELS
        raw = os.fdopen(fd, 'rb')
        fd = -1
        info: ImageHeaderInfo | None = None
        try:
            with raw:
                src_bytes = raw.read(THUMB_MAX_SOURCE_BYTES + 1)
            if len(src_bytes) > THUMB_MAX_SOURCE_BYTES:
                raise HTTPException(413, 'Image too large for thumbnail')
            with Image.open(io.BytesIO(src_bytes)) as opened:
                if opened.width * opened.height > THUMB_MAX_PIXELS:
                    raise HTTPException(413, 'Image dimensions exceed thumbnail limit')
                skip_gif_walk = opened.format == 'GIF' and len(src_bytes) > MAX_PROBE_READ_BYTES
                if skip_gif_walk:
                    frame_count = None
                else:
                    try:
                        frame_count = max(1, int(getattr(opened, 'n_frames', 1) or 1))
                    except (OSError, ValueError, EOFError):
                        frame_count = None
                has_alpha = ('A' in opened.getbands()) or ('transparency' in opened.info)
                im = ImageOps.exif_transpose(opened)
                orig_w, orig_h = int(im.width), int(im.height)
                if skip_gif_walk or (frame_count is not None and frame_count > 1):
                    if im is opened:
                        im.seek(0)
                    im = im.convert('RGBA')
                im.thumbnail((clamped_w, clamped_w), Image.Resampling.LANCZOS)
                out = io.BytesIO()
                try:
                    if im.mode not in ('RGB', 'RGBA'):
                        im = im.convert('RGBA' if 'A' in im.getbands() else 'RGB')
                    avg_color = compute_avg_color(im)
                    im.save(out, format='WEBP', quality=80, method=1)
                    media_type, target_path = 'image/webp', webp_path
                except Exception:
                    out = io.BytesIO()
                    if im.mode != 'RGB':
                        im = im.convert('RGB')
                    avg_color = compute_avg_color(im)
                    im.save(out, format='JPEG', quality=82, optimize=True)
                    media_type, target_path = 'image/jpeg', jpg_path
                data = out.getvalue()
                if orig_w > 0 and orig_h > 0:
                    info = ImageHeaderInfo(
                        width=orig_w, height=orig_h, has_alpha=has_alpha,
                        frame_count=frame_count, avg_color=avg_color, frames_probed=True,
                    )
        except HTTPException:
            raise
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
            raise HTTPException(415, 'Unsupported image for thumbnail') from exc

        if info is not None:
            remember_meta(st, info)

        try:
            bucket.mkdir(parents=True, exist_ok=True)
            tmp_path = bucket / f'.{key_hex}.{os.getpid()}.{time.time_ns()}.tmp'
            tmp_fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(tmp_fd, 'wb') as handle:
                    handle.write(data)
                os.replace(tmp_path, target_path)
            except OSError:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            if info is not None:
                _write_thumb_meta(meta_path, info)
            if int(key_hex[:2], 16) < 4:
                _prune_thumb_cache(cache_dir)
        except OSError:
            pass

        headers = {**base_headers, 'Content-Length': str(len(data)), 'X-Thumb-Cache': 'miss', **meta_headers(info)}
        if head:
            return Response(status_code=200, headers=headers, media_type=media_type)
        return Response(content=data, status_code=200, headers=headers, media_type=media_type)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def warm_thumbnail(profile, wid, path, reveal=False, width=480, generation=False, media=False) -> str:
    """Pre-populate the disk thumbnail cache; skip already-cached files without decoding."""
    if not isinstance(width, int) or isinstance(width, bool):
        return 'skipped'
    clamped_w = max(THUMB_MIN_WIDTH, min(THUMB_MAX_WIDTH, width))
    try:
        fd = media_open(profile, path) if media else file_open(profile, wid, path, reveal, generation)
    except HTTPException:
        return 'skipped'
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > THUMB_MAX_SOURCE_BYTES:
            return 'skipped'
        key_hex = hashlib.sha256(
            f'{profile}|{st.st_dev}|{st.st_ino}|{st.st_mtime_ns}|{st.st_size}|{clamped_w}'.encode()
        ).hexdigest()
        bucket = _thumb_cache_dir() / key_hex[:2]
        if (bucket / f'{key_hex}.webp').is_file() or (bucket / f'{key_hex}.jpg').is_file():
            return 'cached'
    except OSError:
        return 'skipped'
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    try:
        resp = thumbnail_transport(profile, wid, path, reveal=reveal, width=clamped_w, head=True, generation=generation, media=media)
    except HTTPException:
        return 'skipped'
    return 'warmed' if resp.headers.get('X-Thumb-Cache') == 'miss' else 'cached'


def listing(profile,wid,path='',q='',cursor=None,limit=50,reveal=False):
    if not 1<=limit<=200 or len(q)>256: raise HTTPException(400,'Invalid query')
    root=workspace(profile,wid)
    item={'artifact_only':artifact_only_root(root)}
    parts(path,reveal)
    deadline=time.monotonic()+SCAN_SECONDS
    items=[]; visited=0; partial=False
    def scan(rel,depth):
        nonlocal visited,partial
        if time.monotonic()>deadline or visited>=MAX_ENTRIES:
            partial=True; return
        try: fd=open_beneath(root,rel,reveal,directory=True)
        except FileNotFoundError: raise HTTPException(404,'Directory not found') from None
        except OSError: raise HTTPException(403,'Directory access denied') from None
        try:
            with os.scandir(fd) as entries:
                for e in entries:
                    visited+=1
                    if visited>MAX_ENTRIES or time.monotonic()>deadline:
                        partial=True; break
                    child=rel+'/'+e.name if rel else e.name
                    try: parts(child,reveal)
                    except HTTPException: continue
                    st=e.stat(follow_symlinks=False)
                    isdir=stat.S_ISDIR(st.st_mode)
                    if not (isdir or stat.S_ISREG(st.st_mode)): continue
                    if not isdir and not suffix_allowed(item,child): continue
                    if not q or q.casefold() in child.casefold():
                        items.append({'name':e.name,'path':child,'isDirectory':isdir,'byteSize':None if isdir else st.st_size,'mtime':st.st_mtime,'mime':None if isdir else mimetypes.guess_type(child)[0] or 'application/octet-stream'})
                    if q and isdir:
                        if depth<MAX_DEPTH: scan(child,depth+1)
                        else: partial=True
        finally: os.close(fd)
    scan(path,0)
    items.sort(key=lambda i:i['path'])
    revision=digest(items)
    scope=[profile,wid,path,q,reveal,revision]
    last=''
    if cursor:
        if len(cursor)>8192: raise HTTPException(409,'Invalid or stale cursor')
        try:
            data=json.loads(base64.urlsafe_b64decode(cursor))
            if data['scope']!=scope or not isinstance(data.get('last'),str): raise ValueError()
            last=data['last']
        except (ValueError,KeyError,TypeError): raise HTTPException(409,'Invalid or stale cursor') from None
    remaining=[i for i in items if i['path']>last]
    page=remaining[:limit]
    next_cursor=base64.urlsafe_b64encode(json.dumps({'scope':scope,'last':page[-1]['path']}).encode()).decode() if len(remaining)>limit else None
    for entry in page:
        if entry['isDirectory'] or not is_raster_image_path(entry['path'], entry.get('mime')):
            continue
        try:
            item_fd = open_beneath(root, entry['path'], reveal)
        except (OSError, HTTPException):
            continue
        try:
            dims = probe_fd_dimensions(item_fd)
        finally:
            os.close(item_fd)
        if dims is not None:
            entry['width'], entry['height'] = dims
    return {'items':page,'next_cursor':next_cursor,'partial':partial,'workspace_id':wid,'path':path}
