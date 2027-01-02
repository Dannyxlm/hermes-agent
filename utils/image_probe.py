"""Cached, header-only image dimension probing for core session, card, and attachment builders.

Reads only image headers via ``os.pread`` (never decodes pixels) and caches by
``(path, home_scope, check_safety, dev, ino, mtime_ns, size)`` so repeat history reads
pay at most one ``os.stat()`` per referenced image.
"""
from collections import OrderedDict
import copy
import contextlib
import contextvars
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import threading
from typing import Any

RASTER_IMAGE_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff", ".tif",
    ".heic", ".heif", ".ico", ".avif",
})
_EXIF_SAFE_FORMATS = frozenset({"JPEG", "TIFF", "WEBP", "HEIF", "AVIF"})
MAX_PROBE_READ_BYTES = 8 * 1024 * 1024
_CACHE_MAX = 4096
_MAX_TEXT_LINE_CHARS = 4400
_MAX_PATHS_PER_MESSAGE = 32
_MAX_TAGS_EXAMINED = 64
_MISS = object()
_CACHE_LOCK = threading.Lock()
_DIM_CACHE: OrderedDict = OrderedDict()

_EXT_PATTERN = "|".join(sorted((ext.lstrip(".") for ext in RASTER_IMAGE_EXTS), key=len, reverse=True))
_MEDIA_ANCHORED = rf"/\S+?(?:[^\S\n]+\S+?)*?\.(?:{_EXT_PATTERN})(?=[\s`\"'*_,;:)\]}}]|MEDIA:|$)"
_MEDIA_TAG_RE = re.compile(
    r"MEDIA:[ \t]*(?P<path>`[^`\n]+`|\"[^\"\n]+\"|'[^'\n]+'|" + _MEDIA_ANCHORED + r"|[^\s`\"]+)",
    re.IGNORECASE,
)
_REF_TAG_RE = re.compile(
    r"@(?:image|file):(?P<path>\"[^\"\n]+\"|'[^'\n]+'|/\S+?(?=$|[\s,;)\]}]))",
    re.IGNORECASE,
)


class _PreadStream:
    """Read-only seekable view over an open fd via ``os.pread`` with a cumulative read cap."""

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
            raise ValueError(f"unsupported whence: {whence}")
        if target < 0:
            raise ValueError("negative seek position")
        self._pos = target
        return self._pos

    def read(self, n: int | None = -1) -> bytes:
        if self._pos >= self._size:
            return b""
        remaining_budget = self._max_bytes - self._bytes_read
        if remaining_budget <= 0:
            raise OSError("image probe read budget exceeded")
        count = (self._size - self._pos) if (n is None or n < 0) else min(int(n), self._size - self._pos)
        if count <= 0:
            return b""
        to_read = min(count, remaining_budget + 1)
        data = os.pread(self._fd, to_read, self._pos)
        self._bytes_read += len(data)
        if self._bytes_read > self._max_bytes:
            raise OSError("image probe read budget exceeded")
        self._pos += len(data)
        return data

    def close(self) -> None:
        return None


def is_raster_image_path(path: Any) -> bool:
    if not isinstance(path, str) or not path or len(path) > 4096 or "\x00" in path:
        return False
    return PurePosixPath(path).suffix.lower() in RASTER_IMAGE_EXTS


def _orientation_from_header(im) -> int | None:
    from PIL import Image

    if im.format in _EXIF_SAFE_FORMATS:
        try:
            return im.getexif().get(274)
        except Exception:
            return None
    raw_exif = im.info.get("exif") if isinstance(im.info, dict) else None
    if isinstance(raw_exif, (bytes, bytearray)) and raw_exif:
        try:
            exif = Image.Exif()
            exif.load(raw_exif)
            return exif.get(274)
        except Exception:
            return None
    return None


def _read_oriented_size_from_fd(fd: int, size: int) -> tuple[int, int] | None:
    try:
        from PIL import Image

        with Image.open(_PreadStream(fd, size, max_bytes=MAX_PROBE_READ_BYTES)) as im:
            w, h = int(im.size[0]), int(im.size[1])
            if w <= 0 or h <= 0:
                return None
            if _orientation_from_header(im) in (5, 6, 7, 8):
                w, h = h, w
            return (w, h)
    except Exception:
        return None


def _passes_safety(path_str: str, home: Path | None) -> bool:
    from hermes_constants import get_default_hermes_root
    from tools.cards.validate import server_file_problem

    if server_file_problem(path_str) is not None:
        return False
    if home is not None:
        try:
            real = Path(os.path.realpath(path_str))
            hermes_root = get_default_hermes_root().resolve()
            if real.is_relative_to(hermes_root):
                home_real = Path(home).resolve()
                if not real.is_relative_to(home_real):
                    return False
        except OSError:
            return False
    return True


def probe_image_dimensions(
    path: str | Path,
    *,
    check_safety: bool = True,
    home: Path | None = None,
) -> tuple[int, int] | None:
    """Return EXIF-oriented ``(width, height)`` for a local raster image, or ``None``.

    Warm cache hits only perform ``os.stat()`` (no ``open()``, no Pillow header parse).
    """
    path_str = str(path) if isinstance(path, Path) else path
    if not is_raster_image_path(path_str) or not path_str.startswith("/"):
        return None
    try:
        st = os.stat(path_str)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
        return None
    home_key = str(Path(home).resolve()) if home is not None else ""
    cache_key = (path_str, home_key, bool(check_safety), st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        cached = _DIM_CACHE.get(cache_key, _MISS)
        if cached is not _MISS:
            _DIM_CACHE.move_to_end(cache_key)
            return cached

    if check_safety and not _passes_safety(path_str, home):
        dims = None
    else:
        fd = -1
        try:
            fd = os.open(path_str, os.O_RDONLY | os.O_NONBLOCK)
            fst = os.fstat(fd)
            if stat.S_ISREG(fst.st_mode) and fst.st_size > 0:
                dims = _read_oriented_size_from_fd(fd, fst.st_size)
                cache_key = (
                    path_str, home_key, bool(check_safety),
                    fst.st_dev, fst.st_ino, fst.st_mtime_ns, fst.st_size,
                )
            else:
                dims = None
        except OSError:
            dims = None
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    with _CACHE_LOCK:
        _DIM_CACHE[cache_key] = dims
        _DIM_CACHE.move_to_end(cache_key)
        while len(_DIM_CACHE) > _CACHE_MAX:
            _DIM_CACHE.popitem(last=False)
    return dims


def _has_valid_dims(item: dict) -> bool:
    w, h = item.get("width"), item.get("height")
    return type(w) is int and w > 0 and type(h) is int and h > 0


def _card_image_holders(card: dict) -> list[dict]:
    kind = card.get("kind")
    data = card.get("data")
    if not isinstance(data, dict):
        return []
    holders: list[dict] = []
    if kind == "gallery":
        images = data.get("images")
        if isinstance(images, list):
            holders.extend(item for item in images if isinstance(item, dict) and isinstance(item.get("file"), str))
    elif kind == "compose":
        hero = data.get("hero")
        if isinstance(hero, dict) and hero.get("type") == "image" and isinstance(hero.get("file"), str):
            holders.append(hero)
        blocks = data.get("blocks")
        if isinstance(blocks, list):
            holders.extend(
                block for block in blocks
                if isinstance(block, dict) and block.get("type") == "image" and isinstance(block.get("file"), str)
            )
    return holders


def strip_card_image_dimensions(card: dict) -> bool:
    """Remove any model-supplied ``width``/``height`` from card image dicts in-place."""
    if not isinstance(card, dict):
        return False
    changed = False
    for holder in _card_image_holders(card):
        if "width" in holder or "height" in holder:
            holder.pop("width", None)
            holder.pop("height", None)
            changed = True
    return changed


def enrich_card_image_dimensions(
    card: dict,
    *,
    home: Path | None = None,
    probe_cache: dict[str, tuple[int, int] | None] | None = None,
) -> bool:
    """Probe and overwrite ``width``/``height`` on gallery/compose card image dicts in-place.

    Never trusts model-supplied numbers: overwrites with the probed size, or drops
    ``width``/``height`` when the probe returns nothing.
    """
    if not isinstance(card, dict):
        return False
    changed = False
    for holder in _card_image_holders(card):
        file_path = holder["file"]
        dims = _probe_cached(file_path, home=home, probe_cache=probe_cache)
        if dims is not None:
            if holder.get("width") != dims[0] or holder.get("height") != dims[1]:
                holder["width"], holder["height"] = dims
                changed = True
        else:
            if "width" in holder or "height" in holder:
                holder.pop("width", None)
                holder.pop("height", None)
                changed = True
    return changed


def collect_card_image_dimensions(
    card: dict,
    *,
    home: Path | None = None,
    probe_cache: dict[str, tuple[int, int] | None] | None = None,
) -> dict[str, dict[str, int]]:
    """Return ``{file_path: {"width": w, "height": h}}`` by always probing card raster images."""
    if not isinstance(card, dict):
        return {}
    out: dict[str, dict[str, int]] = {}
    for holder in _card_image_holders(card):
        file_path = holder["file"]
        dims = _probe_cached(file_path, home=home, probe_cache=probe_cache)
        if dims is not None:
            out[file_path] = {"width": dims[0], "height": dims[1]}
    if card.get("kind") == "link":
        data = card.get("data")
        link_img = data.get("image") if isinstance(data, dict) else None
        if isinstance(link_img, str):
            dims = _probe_cached(link_img, home=home, probe_cache=probe_cache)
            if dims is not None:
                out[link_img] = {"width": dims[0], "height": dims[1]}
    return out


def _probe_cached(
    path: str,
    *,
    home: Path | None = None,
    probe_cache: dict[str, tuple[int, int] | None] | None = None,
) -> tuple[int, int] | None:
    if probe_cache is not None and path in probe_cache:
        return probe_cache[path]
    dims = probe_image_dimensions(path, check_safety=True, home=home)
    if probe_cache is not None:
        probe_cache[path] = dims
    return dims


def _clean_token(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] in "\"'`" and value[-1] == value[0]:
        return value[1:-1]
    value = value.rstrip("`\"")
    while value and value[-1] in ".,;:!?" and not is_raster_image_path(value):
        value = value[:-1]
    return value


def _extract_text_image_paths(text: Any) -> list[str]:
    if not isinstance(text, str) or not text:
        return []
    found: list[str] = []
    examined = 0
    for line in text.splitlines():
        if len(line) > _MAX_TEXT_LINE_CHARS:
            continue
        has_media = "MEDIA:" in line or "media:" in line
        has_ref = "@image:" in line or "@file:" in line
        if not has_media and not has_ref:
            continue
        if has_media:
            for match in _MEDIA_TAG_RE.finditer(line):
                examined += 1
                cleaned = _clean_token(match.group("path"))
                if is_raster_image_path(cleaned) and cleaned.startswith("/"):
                    found.append(cleaned)
                    if len(found) >= _MAX_PATHS_PER_MESSAGE:
                        return found
                if examined >= _MAX_TAGS_EXAMINED:
                    return found
        if has_ref:
            for match in _REF_TAG_RE.finditer(line):
                examined += 1
                cleaned = _clean_token(match.group("path"))
                if is_raster_image_path(cleaned) and cleaned.startswith("/"):
                    found.append(cleaned)
                    if len(found) >= _MAX_PATHS_PER_MESSAGE:
                        return found
                if examined >= _MAX_TAGS_EXAMINED:
                    return found
    return found


def _attachment_path(entry: dict) -> str | None:
    for key in ("path", "file_path", "file", "url"):
        val = entry.get(key)
        if isinstance(val, str) and is_raster_image_path(val) and val.startswith("/"):
            return val
    return None


def _enrich_attachment_list(
    attachments: list,
    dims_out: dict[str, dict[str, int]],
    *,
    home: Path | None,
    probe_cache: dict[str, tuple[int, int] | None] | None,
) -> tuple[list, bool]:
    changed = False
    out = None
    for idx, entry in enumerate(attachments):
        if not isinstance(entry, dict):
            continue
        path = _attachment_path(entry)
        if not path:
            continue
        if _has_valid_dims(entry):
            dims_out[path] = {"width": entry["width"], "height": entry["height"]}
            continue
        dims = _probe_cached(path, home=home, probe_cache=probe_cache)
        if dims is None:
            continue
        dims_out[path] = {"width": dims[0], "height": dims[1]}
        if out is None:
            out = list(attachments)
        out[idx] = {**entry, "width": dims[0], "height": dims[1]}
        changed = True
    return (out if out is not None else attachments), changed


def _parse_show_card_tool_calls(tool_calls: Any) -> list[dict]:
    if isinstance(tool_calls, str):
        if "show_card" not in tool_calls:
            return []
        try:
            tool_calls = json.loads(tool_calls)
        except (ValueError, TypeError):
            return []
    if not isinstance(tool_calls, list):
        return []
    cards: list[dict] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function")
        if not isinstance(fn, dict) or fn.get("name") != "show_card":
            continue
        raw_args = fn.get("arguments")
        if isinstance(raw_args, dict):
            cards.append(raw_args)
        elif isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
                if isinstance(parsed, dict):
                    cards.append(parsed)
            except (ValueError, TypeError):
                pass
    return cards


def enrich_message_image_dimensions(
    message: dict,
    *,
    home: Path | None = None,
    probe_cache: dict[str, tuple[int, int] | None] | None = None,
) -> dict:
    """Attach optional ``width``/``height`` on image attachments & cards, plus ``image_dimensions`` map."""
    if not isinstance(message, dict):
        return message
    dims_out: dict[str, dict[str, int]] = {}
    existing_dims = message.get("image_dimensions")
    if isinstance(existing_dims, dict):
        dims_out.update(existing_dims)
    updates: dict[str, Any] = {}

    # 1. Structured attachments on message and display_metadata
    attachments = message.get("attachments")
    if isinstance(attachments, list) and attachments:
        new_att, att_changed = _enrich_attachment_list(attachments, dims_out, home=home, probe_cache=probe_cache)
        if att_changed:
            updates["attachments"] = new_att

    dm = message.get("display_metadata")
    if isinstance(dm, dict):
        dm_att = dm.get("attachments")
        if isinstance(dm_att, list) and dm_att:
            new_dm_att, dm_changed = _enrich_attachment_list(dm_att, dims_out, home=home, probe_cache=probe_cache)
            if dm_changed:
                updates["display_metadata"] = {**dm, "attachments": new_dm_att}
    elif isinstance(dm, str) and "attachments" in dm:
        try:
            parsed_dm = json.loads(dm)
        except (ValueError, TypeError):
            parsed_dm = None
        if isinstance(parsed_dm, dict) and isinstance(parsed_dm.get("attachments"), list):
            _enrich_attachment_list(parsed_dm["attachments"], dims_out, home=home, probe_cache=probe_cache)

    # 2. Text references (MEDIA:, @image:, @file:) across content/display_content/text
    text_probed = 0
    for field in ("content", "display_content", "text"):
        if text_probed >= _MAX_PATHS_PER_MESSAGE:
            break
        val = message.get(field)
        if isinstance(val, str):
            for path in _extract_text_image_paths(val):
                if text_probed >= _MAX_PATHS_PER_MESSAGE:
                    break
                if path not in dims_out:
                    text_probed += 1
                    dims = _probe_cached(path, home=home, probe_cache=probe_cache)
                    if dims is not None:
                        dims_out[path] = {"width": dims[0], "height": dims[1]}
        elif isinstance(val, list):
            for part in val:
                if text_probed >= _MAX_PATHS_PER_MESSAGE:
                    break
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    for path in _extract_text_image_paths(part["text"]):
                        if text_probed >= _MAX_PATHS_PER_MESSAGE:
                            break
                        if path not in dims_out:
                            text_probed += 1
                            dims = _probe_cached(path, home=home, probe_cache=probe_cache)
                            if dims is not None:
                                dims_out[path] = {"width": dims[0], "height": dims[1]}

    # 3. Assistant show_card tool calls
    if message.get("tool_calls"):
        for card in _parse_show_card_tool_calls(message["tool_calls"]):
            dims_out.update(collect_card_image_dimensions(card, home=home, probe_cache=probe_cache))

    # 4. Tool message carrying show_card args (WS _history_to_messages)
    if message.get("role") == "tool" and message.get("name") == "show_card" and isinstance(message.get("args"), dict):
        args_copy = copy.deepcopy(message["args"])
        if enrich_card_image_dimensions(args_copy, home=home, probe_cache=probe_cache):
            updates["args"] = args_copy
        dims_out.update(collect_card_image_dimensions(args_copy, home=home, probe_cache=probe_cache))

    if dims_out:
        updates["image_dimensions"] = dims_out
    if not updates:
        return message
    return {**message, **updates}


_PROBED_PATHS_COLLECTOR: contextvars.ContextVar[set[str] | None] = contextvars.ContextVar(
    "image_probe_paths_collector", default=None
)


@contextlib.contextmanager
def collect_probed_image_paths():
    """Collect local image paths probed during ``enrich_messages_image_dimensions``."""
    collected: set[str] = set()
    token = _PROBED_PATHS_COLLECTOR.set(collected)
    try:
        yield collected
    finally:
        _PROBED_PATHS_COLLECTOR.reset(token)


def enrich_messages_image_dimensions(messages: list[dict], *, home: Path | None = None) -> list[dict]:
    """Enrich a list of projected display/history messages sharing a single per-page probe cache."""
    if not messages:
        return messages
    page_cache: dict[str, tuple[int, int] | None] = {}
    enriched = [enrich_message_image_dimensions(msg, home=home, probe_cache=page_cache) for msg in messages]
    collector = _PROBED_PATHS_COLLECTOR.get()
    if collector is not None and page_cache:
        collector.update(page_cache.keys())
    return enriched
