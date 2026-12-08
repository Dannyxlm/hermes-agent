"""Header-only image metadata probe and thumbnail average color for CloudSeed mobile.

Never decodes original image pixels during header probes; reads only via ``os.pread``
so open file descriptors keep their position and remain owned by the caller.
"""
from collections import OrderedDict
from dataclasses import dataclass
import io
import os
from pathlib import PurePosixPath
import stat
import threading

RASTER_IMAGE_EXTS = frozenset({
    '.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.tiff', '.tif',
    '.heic', '.heif', '.ico', '.avif',
})
_EXIF_SAFE_FORMATS = frozenset({'JPEG', 'TIFF', 'WEBP', 'HEIF', 'AVIF'})
MAX_PROBE_READ_BYTES = 8 * 1024 * 1024
_CACHE_MAX = 4096
_MISS = object()
_CACHE_LOCK = threading.Lock()
_META_CACHE: OrderedDict = OrderedDict()


@dataclass(frozen=True)
class ImageHeaderInfo:
    width: int
    height: int
    has_alpha: bool
    frame_count: int | None = None
    avg_color: str | None = None
    frames_probed: bool = False


class _PreadStream:
    """Read-only seekable file-like view over an open fd using ``os.pread``.

    Never modifies the descriptor's seek offset, never closes ``fd``, and raises
    ``OSError`` once cumulative bytes read exceed ``max_bytes``.
    """

    def __init__(self, fd: int, size: int, *, max_bytes: int = MAX_PROBE_READ_BYTES):
        self._fd = fd
        self._size = max(0, int(size))
        self._max_bytes = max(0, int(max_bytes))
        self._bytes_read = 0
        self._pos = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def writable(self) -> bool:
        return False

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if whence == os.SEEK_SET:
            target = offset
        elif whence == os.SEEK_CUR:
            target = self._pos + offset
        elif whence == os.SEEK_END:
            target = self._size + offset
        else:
            raise ValueError(f'unsupported whence: {whence}')
        if target < 0:
            raise ValueError('negative seek position')
        self._pos = target
        return self._pos

    def read(self, n: int | None = -1) -> bytes:
        if self._pos >= self._size:
            return b''
        remaining_budget = self._max_bytes - self._bytes_read
        if remaining_budget <= 0:
            raise OSError('image probe read budget exceeded')
        if n is None or n < 0:
            count = self._size - self._pos
        else:
            count = min(int(n), self._size - self._pos)
        if count <= 0:
            return b''
        to_read = min(count, remaining_budget + 1)
        data = os.pread(self._fd, to_read, self._pos)
        self._bytes_read += len(data)
        if self._bytes_read > self._max_bytes:
            raise OSError('image probe read budget exceeded')
        self._pos += len(data)
        return data

    def close(self) -> None:
        return None


def is_raster_image_path(path: str | None, mime: str | None = None) -> bool:
    ext = PurePosixPath(path or '').suffix.lower()
    clean_mime = (mime or '').lower().split(';', 1)[0].strip()
    if ext == '.svg' or clean_mime == 'image/svg+xml':
        return False
    return ext in RASTER_IMAGE_EXTS or clean_mime.startswith('image/')


def stat_cache_key(st: os.stat_result) -> tuple[int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def get_cached_meta(st: os.stat_result):
    key = stat_cache_key(st)
    with _CACHE_LOCK:
        value = _META_CACHE.get(key, _MISS)
        if value is not _MISS:
            _META_CACHE.move_to_end(key)
        return value


def remember_meta(st: os.stat_result, info: ImageHeaderInfo | None) -> None:
    key = stat_cache_key(st)
    with _CACHE_LOCK:
        existing = _META_CACHE.get(key)
        # Preserve already-known avg_color and frame probe result if a less-complete probe writes later.
        if info is not None and isinstance(existing, ImageHeaderInfo):
            avg_color = info.avg_color if info.avg_color is not None else existing.avg_color
            frames_probed = info.frames_probed or existing.frames_probed
            frame_count = info.frame_count if info.frames_probed else existing.frame_count
            info = ImageHeaderInfo(
                width=info.width, height=info.height, has_alpha=info.has_alpha,
                frame_count=frame_count, avg_color=avg_color, frames_probed=frames_probed,
            )
        _META_CACHE[key] = info
        _META_CACHE.move_to_end(key)
        while len(_META_CACHE) > _CACHE_MAX:
            _META_CACHE.popitem(last=False)


def _orientation_from_header(im) -> int | None:
    """Read EXIF orientation without triggering pixel decode (``PNG.getexif()`` calls ``load()``)."""
    from PIL import Image

    if im.format in _EXIF_SAFE_FORMATS:
        try:
            return im.getexif().get(274)
        except Exception:
            return None
    raw_exif = im.info.get('exif') if isinstance(im.info, dict) else None
    if isinstance(raw_exif, (bytes, bytearray)) and raw_exif:
        try:
            exif = Image.Exif()
            exif.load(raw_exif)
            return exif.get(274)
        except Exception:
            return None
    return None


def probe_image_header(im, *, include_frames: bool = True) -> ImageHeaderInfo | None:
    """Extract oriented pixel size, alpha flag, and (optionally) frame count from a Pillow image."""
    w, h = int(im.size[0]), int(im.size[1])
    if w <= 0 or h <= 0:
        return None
    if _orientation_from_header(im) in (5, 6, 7, 8):
        w, h = h, w
    has_alpha = ('A' in im.getbands()) or ('transparency' in getattr(im, 'info', {}))
    frame_count: int | None = None
    if include_frames:
        try:
            frame_count = max(1, int(getattr(im, 'n_frames', 1) or 1))
        except (OSError, ValueError, EOFError):
            frame_count = None
    return ImageHeaderInfo(
        width=w, height=h, has_alpha=has_alpha, frame_count=frame_count, frames_probed=include_frames,
    )


def probe_fd(fd: int, st: os.stat_result | None = None, *, include_frames: bool = True) -> ImageHeaderInfo | None:
    """Header-only image metadata probe on an open descriptor, cached by stat identity.

    Listings and indexes pass ``include_frames=False`` (via :func:`probe_fd_dimensions`)
    so multi-frame GIFs never walk the file; header routes pass ``include_frames=True``
    under the 8 MiB cumulative read budget and omit ``X-Image-Frame-Count`` if it trips.
    """
    if st is None:
        try:
            st = os.fstat(fd)
        except OSError:
            return None
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
        return None
    cached = get_cached_meta(st)
    if cached is None:
        return None
    if isinstance(cached, ImageHeaderInfo) and (not include_frames or cached.frames_probed):
        return cached
    info: ImageHeaderInfo | None = None
    try:
        from PIL import Image

        with Image.open(_PreadStream(fd, st.st_size, max_bytes=MAX_PROBE_READ_BYTES)) as im:
            info = probe_image_header(im, include_frames=include_frames)
    except Exception:
        info = None
    remember_meta(st, info)
    return get_cached_meta(st) if info is not None else None


def probe_fd_dimensions(fd: int, st: os.stat_result | None = None) -> tuple[int, int] | None:
    info = probe_fd(fd, st, include_frames=False)
    return (info.width, info.height) if info is not None else None


def compute_avg_color(im) -> str:
    """Average colour as lowercase ``#rrggbb`` from an already-decoded (thumbnail) Pillow image."""
    from PIL import Image

    rgb = im if im.mode == 'RGB' else im.convert('RGB')
    r, g, b = rgb.resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))
    return f'#{int(r):02x}{int(g):02x}{int(b):02x}'


def avg_color_from_bytes(thumb_bytes: bytes) -> str | None:
    """Fallback for pre-existing disk-cached thumbnails that lack a ``.meta.json`` sidecar."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(thumb_bytes)) as im:
            return compute_avg_color(im)
    except Exception:
        return None


def meta_headers(info: ImageHeaderInfo | None) -> dict[str, str]:
    if info is None:
        return {}
    headers = {
        'X-Image-Width': str(info.width),
        'X-Image-Height': str(info.height),
        'X-Image-Has-Alpha': 'true' if info.has_alpha else 'false',
    }
    if info.frame_count is not None:
        headers['X-Image-Frame-Count'] = str(info.frame_count)
    if info.avg_color:
        headers['X-Image-Avg-Color'] = info.avg_color
    return headers


def info_to_dict(info: ImageHeaderInfo) -> dict:
    data = {
        'width': info.width,
        'height': info.height,
        'has_alpha': info.has_alpha,
    }
    if info.frame_count is not None:
        data['frame_count'] = info.frame_count
    if info.avg_color:
        data['avg_color'] = info.avg_color
    return data


def info_from_dict(data) -> ImageHeaderInfo | None:
    if not isinstance(data, dict):
        return None
    w, h = data.get('width'), data.get('height')
    has_alpha, frame_count = data.get('has_alpha'), data.get('frame_count')
    avg_color = data.get('avg_color')
    if type(w) is not int or w <= 0 or type(h) is not int or h <= 0 or type(has_alpha) is not bool:
        return None
    if frame_count is not None and (type(frame_count) is not int or frame_count < 1):
        frame_count = None
    if avg_color is not None and (not isinstance(avg_color, str) or len(avg_color) != 7 or not avg_color.startswith('#')):
        avg_color = None
    return ImageHeaderInfo(
        width=w, height=h, has_alpha=has_alpha, frame_count=frame_count,
        avg_color=avg_color, frames_probed=True,
    )
