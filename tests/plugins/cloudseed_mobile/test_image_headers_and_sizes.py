"""Item 4: thumbnail width cap 1440, image response headers (without decoding originals on download),
and pixel dimensions on deliverables / files index / workspace listings."""
import io
import os
import struct
import zlib
from pathlib import Path

from PIL import Image

from tests.plugins.test_cloudseed_mobile import P, client as _client
from tests.plugins.cloudseed_mobile.test_workspace_files import setup_root

client = _client


def _save_jpeg_with_exif_orientation(path: Path, size=(200, 100), orientation=6, color=(20, 120, 220)):
    img = Image.new("RGB", size, color)
    exif = img.getexif()
    exif[274] = orientation  # 90° CW -> displayed 100x200
    img.save(path, format="JPEG", exif=exif)


def _save_rgba_png(path: Path, size=(320, 180), color=(240, 40, 80, 160)):
    Image.new("RGBA", size, color).save(path, format="PNG")


def _save_animated_gif(path: Path, size=(120, 80), frames=3):
    imgs = [Image.new("RGB", size, (i * 70, 50, 180)) for i in range(frames)]
    imgs[0].save(path, format="GIF", save_all=True, append_images=imgs[1:], duration=80, loop=0)


def test_thumb_max_width_raised_to_1440(client):
    from plugins.cloudseed_mobile import workspace_files as files

    assert files.THUMB_MAX_WIDTH == 1440
    c, home = client
    root, wid = setup_root(c, home)
    Image.new("RGB", (2400, 1200), (40, 100, 180)).save(root / "outputs/wide.png", format="PNG")
    resp = c.get(
        P + "/workspace-files/thumbnail",
        params={"profile": "default", "workspace_id": wid, "path": "outputs/wide.png", "w": 1440},
    )
    assert resp.status_code == 200
    with Image.open(io.BytesIO(resp.content)) as thumb:
        assert thumb.size == (1440, 720)


def test_thumbnail_headers_on_miss_and_hit_for_exif_alpha_and_animated(client):
    c, home = client
    root, wid = setup_root(c, home)
    _save_jpeg_with_exif_orientation(root / "outputs/rotated.jpg", size=(200, 100), orientation=6, color=(10, 100, 200))
    _save_rgba_png(root / "outputs/alpha.png", size=(320, 180), color=(250, 20, 40, 200))
    _save_animated_gif(root / "outputs/anim.gif", size=(120, 80), frames=3)

    # EXIF-rotated JPEG: 200x100 stored, 100x200 oriented
    for expected_cache in ("miss", "hit"):
        r = c.get(
            P + "/workspace-files/thumbnail",
            params={"profile": "default", "workspace_id": wid, "path": "outputs/rotated.jpg", "w": 480},
        )
        assert r.status_code == 200
        assert r.headers["x-thumb-cache"] == expected_cache
        assert r.headers["x-image-width"] == "100"
        assert r.headers["x-image-height"] == "200"
        assert r.headers["x-image-has-alpha"] == "false"
        assert r.headers["x-image-frame-count"] == "1"
        avg = r.headers["x-image-avg-color"]
        assert avg.startswith("#") and len(avg) == 7

    # RGBA PNG
    r = c.get(
        P + "/workspace-files/thumbnail",
        params={"profile": "default", "workspace_id": wid, "path": "outputs/alpha.png", "w": 240},
    )
    assert r.status_code == 200
    assert r.headers["x-image-width"] == "320"
    assert r.headers["x-image-height"] == "180"
    assert r.headers["x-image-has-alpha"] == "true"
    assert r.headers["x-image-frame-count"] == "1"
    assert r.headers["x-image-avg-color"].startswith("#") and len(r.headers["x-image-avg-color"]) == 7

    # Animated GIF
    r = c.get(
        P + "/workspace-files/thumbnail",
        params={"profile": "default", "workspace_id": wid, "path": "outputs/anim.gif", "w": 240},
    )
    assert r.status_code == 200
    assert r.headers["x-image-width"] == "120"
    assert r.headers["x-image-height"] == "80"
    assert r.headers["x-image-frame-count"] == "3"
    assert r.headers["x-image-avg-color"].startswith("#") and len(r.headers["x-image-avg-color"]) == 7


def test_download_headers_never_decode_original_pixels(client, monkeypatch):
    c, home = client
    root, wid = setup_root(c, home)
    _save_rgba_png(root / "outputs/orig.png", size=(640, 360), color=(30, 60, 90, 255))
    _save_jpeg_with_exif_orientation(root / "outputs/portrait.jpg", size=(400, 200), orientation=6)

    def _forbid_decode(self):
        raise AssertionError(f"download route decoded pixels for {self.format} {self.size}")

    monkeypatch.setattr(Image.Image, "load", _forbid_decode)

    r_png = c.get(
        P + "/workspace-files/download",
        params={"profile": "default", "workspace_id": wid, "path": "outputs/orig.png"},
    )
    assert r_png.status_code == 200
    assert r_png.headers["x-image-width"] == "640"
    assert r_png.headers["x-image-height"] == "360"
    assert r_png.headers["x-image-has-alpha"] == "true"
    assert r_png.headers["x-image-frame-count"] == "1"
    # Avg color is NOT computed by decoding the original on download when not cached
    assert "x-image-avg-color" not in r_png.headers

    r_jpg = c.head(
        P + "/workspace-files/download",
        params={"profile": "default", "workspace_id": wid, "path": "outputs/portrait.jpg"},
    )
    assert r_jpg.status_code == 200
    assert r_jpg.headers["x-image-width"] == "200"
    assert r_jpg.headers["x-image-height"] == "400"
    assert r_jpg.headers["x-image-has-alpha"] == "false"
    assert r_jpg.headers["x-image-frame-count"] == "1"


def test_download_reuses_cached_avg_color_after_thumbnail(client, monkeypatch):
    c, home = client
    root, wid = setup_root(c, home)
    _save_rgba_png(root / "outputs/cached.png", size=(200, 100), color=(16, 128, 240, 255))

    r_thumb = c.get(
        P + "/workspace-files/thumbnail",
        params={"profile": "default", "workspace_id": wid, "path": "outputs/cached.png", "w": 160},
    )
    assert r_thumb.status_code == 200
    expected_avg = r_thumb.headers["x-image-avg-color"]

    monkeypatch.setattr(Image.Image, "load", lambda self: (_ for _ in ()).throw(AssertionError("decoded")))
    r_dl = c.get(
        P + "/workspace-files/download",
        params={"profile": "default", "workspace_id": wid, "path": "outputs/cached.png"},
    )
    assert r_dl.status_code == 200
    assert r_dl.headers["x-image-avg-color"] == expected_avg
    assert r_dl.headers["x-image-width"] == "200"
    assert r_dl.headers["x-image-height"] == "100"


def test_deliverables_and_listing_include_image_dimensions(client):
    c, home = client
    root, wid = setup_root(c, home)
    img_path = root / "outputs/chart.png"
    _save_rgba_png(img_path, size=(800, 450))
    (root / "outputs/notes.txt").write_text("plain text")

    # Workspace listing carries width/height on images only
    listing = c.get(P + "/workspace-files", params={"profile": "default", "workspace_id": wid, "path": "outputs"}).json()
    by_name = {item["name"]: item for item in listing["items"]}
    assert by_name["chart.png"]["width"] == 800
    assert by_name["chart.png"]["height"] == 450
    assert "width" not in by_name["notes.txt"]

    # Deliverables projection carries width/height on MEDIA: image file rows
    from plugins.cloudseed_mobile import deliverables, workspace_files as files

    ws_items = files.workspaces("default")["items"]
    rows = deliverables.project(
        "default",
        {"id": "s1", "title": "Test", "cwd": str(root)},
        [{"id": 1, "role": "assistant", "content": f"MEDIA:{img_path}\n", "timestamp": 1700000000}],
        ws_items,
    )
    assert len(rows) == 1
    assert rows[0]["width"] == 800
    assert rows[0]["height"] == 450


def _make_over_budget_gif(path: Path, pad_bytes: int = 9 * 1024 * 1024):
    """Valid 2-frame GIF89a with ~9 MiB of comment extension blocks between frame 1 and frame 2.

    Opening frame 1 reads < 1 KB; counting frames with ``n_frames`` must walk > 8 MiB.
    """
    buf = io.BytesIO()
    f1 = Image.new("RGB", (64, 48), (10, 20, 30))
    f2 = Image.new("RGB", (64, 48), (40, 50, 60))
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=100, loop=0)
    raw = buf.getvalue()
    assert raw.endswith(b"\x3b")
    # Insert valid GIF89a comment extension blocks (0x21 0xFE, 255-byte sub-blocks, 0x00) before trailer.
    sub_block = b"\xff" + (b"A" * 255)
    chunk_blocks = (pad_bytes // 256)
    comment = b"\x21\xfe" + (sub_block * chunk_blocks) + b"\x00"
    # Insert comment before the second image descriptor (0x2c) so frame 1 is at offset < 1 KB.
    first_img = raw.index(b"\x2c")
    second_img = raw.index(b"\x2c", first_img + 1)
    path.write_bytes(raw[:second_img] + comment + raw[second_img:])


def _make_over_budget_animated_webp(path: Path, pad_bytes: int = 9 * 1024 * 1024):
    """Valid animated WebP with an extra >8 MiB RIFF chunk so full-file readers exceed the 8 MiB budget."""
    buf = io.BytesIO()
    f1 = Image.new("RGB", (80, 60), (200, 100, 50))
    f2 = Image.new("RGB", (80, 60), (50, 100, 200))
    f1.save(buf, format="WEBP", save_all=True, append_images=[f2], duration=100, loop=0)
    raw = buf.getvalue()
    assert raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    # Append a valid even-sized JUNK RIFF chunk and update the RIFF size header.
    pad_len = pad_bytes + (pad_bytes % 2)
    junk_chunk = b"JUNK" + struct.pack("<I", pad_len) + (b"\x00" * pad_len)
    body = raw[8:] + junk_chunk
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)


def _make_60000_png_header(path: Path):
    """Minimal PNG carrying a 60,000x60,000 IHDR (3.6 billion pixels) without real pixel data."""
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">IIBBBBB", 60000, 60000, 8, 2, 0, 0, 0)
    ihdr_crc = zlib.crc32(b"IHDR" + ihdr_data) & 0xFFFFFFFF
    ihdr = struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + struct.pack(">I", ihdr_crc)
    iend_crc = zlib.crc32(b"IEND") & 0xFFFFFFFF
    iend = struct.pack(">I", 0) + b"IEND" + struct.pack(">I", iend_crc)
    path.write_bytes(sig + ihdr + iend)


def test_p2_4_pread_budget_size_only_probe_and_omitted_frame_count(client):
    from plugins.cloudseed_mobile import image_probe as plugin_probe
    from utils import image_probe as core_probe

    assert plugin_probe.MAX_PROBE_READ_BYTES == 8 * 1024 * 1024
    assert core_probe.MAX_PROBE_READ_BYTES == 8 * 1024 * 1024

    c, home = client
    root, wid = setup_root(c, home)
    big_gif = root / "outputs/huge_anim.gif"
    big_webp = root / "outputs/huge_anim.webp"
    _make_over_budget_gif(big_gif)
    _make_over_budget_animated_webp(big_webp)

    # Listing uses size-only probe (never walks n_frames): GIF gets size fast without tripping budget;
    # over-budget WebP gets no size fields and does not fail.
    listing = c.get(P + "/workspace-files", params={"profile": "default", "workspace_id": wid, "path": "outputs"}).json()
    by_name = {item["name"]: item for item in listing["items"]}
    assert by_name["huge_anim.gif"]["width"] == 64
    assert by_name["huge_anim.gif"]["height"] == 48
    assert "width" not in by_name["huge_anim.webp"]

    # /download on over-budget GIF keeps width/height/has-alpha and omits X-Image-Frame-Count when budget trips.
    r_gif = c.head(
        P + "/workspace-files/download",
        params={"profile": "default", "workspace_id": wid, "path": "outputs/huge_anim.gif"},
    )
    assert r_gif.status_code == 200
    assert r_gif.headers["x-image-width"] == "64"
    assert r_gif.headers["x-image-height"] == "48"
    assert "x-image-frame-count" not in r_gif.headers

    # /download on over-budget WebP still returns 200 and simply omits image headers.
    r_webp = c.head(
        P + "/workspace-files/download",
        params={"profile": "default", "workspace_id": wid, "path": "outputs/huge_anim.webp"},
    )
    assert r_webp.status_code == 200
    assert "x-image-width" not in r_webp.headers
    assert "x-image-frame-count" not in r_webp.headers

    # Core probe also enforces the 8 MiB budget cleanly (GIF size-only succeeds, WebP returns None).
    assert core_probe.probe_image_dimensions(big_gif, check_safety=False) == (64, 48)
    assert core_probe.probe_image_dimensions(big_webp, check_safety=False) is None


def test_p2_4_hostile_files_return_none_without_raising(tmp_path):
    from plugins.cloudseed_mobile import image_probe as plugin_probe
    from utils import image_probe as core_probe

    trunc = tmp_path / "trunc.png"
    trunc.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00")

    junk = tmp_path / "junk.jpg"
    junk.write_bytes(b"definitely not a jpeg image payload" * 100)

    bomb = tmp_path / "bomb.png"
    _make_60000_png_header(bomb)

    txt = tmp_path / "note.txt"
    txt.write_text("hello")
    sym_non_img = tmp_path / "link.png"
    sym_non_img.symlink_to(txt)

    fifo = tmp_path / "pipe.png"
    os.mkfifo(fifo)

    for hostile in (trunc, junk, sym_non_img, fifo):
        assert core_probe.probe_image_dimensions(hostile, check_safety=False) is None
        if hostile != fifo:
            fd = os.open(hostile, os.O_RDONLY | os.O_NONBLOCK)
            try:
                assert plugin_probe.probe_fd_dimensions(fd) is None
                assert plugin_probe.probe_fd(fd) is None
            finally:
                os.close(fd)

    # 60,000x60,000 header must never crash or raise DecompressionBombError.
    core_dims = core_probe.probe_image_dimensions(bomb, check_safety=False)
    assert core_dims is None or core_dims == (60000, 60000)
    fd = os.open(bomb, os.O_RDONLY | os.O_NONBLOCK)
    try:
        plugin_dims = plugin_probe.probe_fd_dimensions(fd)
        assert plugin_dims is None or plugin_dims == (60000, 60000)
    finally:
        os.close(fd)


def test_p3_thumb_cache_prune_does_not_count_meta_sidecars_toward_file_limit(tmp_path, monkeypatch):
    from plugins.cloudseed_mobile import workspace_files as files

    cache_dir = tmp_path / "thumbs"
    bucket = cache_dir / "ab"
    bucket.mkdir(parents=True)
    # 4 thumbnails + 4 .meta.json sidecars = 8 files total, but only 4 thumbnails <= cap of 4.
    for i in range(4):
        (bucket / f"k{i}.webp").write_bytes(b"img")
        (bucket / f"k{i}.meta.json").write_text('{"width":1,"height":1,"has_alpha":false}', encoding="utf-8")

    monkeypatch.setattr(files, "THUMB_CACHE_MAX_FILES", 4)
    files._prune_thumb_cache(cache_dir)
    assert len(list(bucket.glob("*.webp"))) == 4
    assert len(list(bucket.glob("*.meta.json"))) == 4


def test_p3_4_remember_meta_returns_merged_info_and_probe_fd_never_returns_miss(tmp_path, monkeypatch):
    from plugins.cloudseed_mobile import image_probe as plugin_probe

    img_path = tmp_path / "sample.png"
    Image.new("RGB", (120, 80), (10, 20, 30)).save(img_path, format="PNG")
    st = os.stat(img_path)

    # Pre-seed avg_color, then remember_meta without avg_color returns merged info.
    with_color = plugin_probe.ImageHeaderInfo(
        width=120, height=80, has_alpha=False, frame_count=1, avg_color="#0a141e", frames_probed=True,
    )
    assert plugin_probe.remember_meta(st, with_color) == with_color

    header_only = plugin_probe.ImageHeaderInfo(
        width=120, height=80, has_alpha=False, frame_count=None, avg_color=None, frames_probed=False,
    )
    merged = plugin_probe.remember_meta(st, header_only)
    assert isinstance(merged, plugin_probe.ImageHeaderInfo)
    assert merged.avg_color == "#0a141e"
    assert merged.frame_count == 1
    assert merged.frames_probed is True

    # Evicting the cache immediately after remember_meta must NOT cause probe_fd to return _MISS.
    plugin_probe._META_CACHE.clear()
    orig_remember = plugin_probe.remember_meta

    def _remember_then_evict(stat_res, info):
        result = orig_remember(stat_res, info)
        plugin_probe._META_CACHE.clear()
        return result

    monkeypatch.setattr(plugin_probe, "remember_meta", _remember_then_evict)
    fd = os.open(img_path, os.O_RDONLY)
    try:
        probed = plugin_probe.probe_fd(fd, st)
    finally:
        os.close(fd)
    assert isinstance(probed, plugin_probe.ImageHeaderInfo)
    assert (probed.width, probed.height) == (120, 80)
