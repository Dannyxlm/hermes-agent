"""Item 4: pixel width & height on attachments, MEDIA:, card images, and history projections."""
import json
import os
import time
from pathlib import Path

import pytest
from PIL import Image

import model_tools
from hermes_constants import get_hermes_home
from tools.registry import invalidate_check_fn_cache


def _make_png(path: Path, size=(320, 200), color=(30, 90, 150)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format="PNG")
    return path


def _make_rotated_jpg(path: Path, size=(400, 200), orientation=6):
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, (100, 120, 140))
    exif = img.getexif()
    exif[274] = orientation  # displayed 200x400
    img.save(path, format="JPEG", exif=exif)
    return path


def test_p3_image_meta_preserves_existing_raw_dimensions_for_desktop_and_321(tmp_path):
    from tui_gateway.server import _image_meta

    jpg = _make_rotated_jpg(tmp_path / "portrait.jpg", size=(400, 200), orientation=6)
    meta = _image_meta(jpg)
    assert meta["width"] == 400
    assert meta["height"] == 200


def test_p2_3_card_normalize_and_receipt_untouched_and_probes_overwrite_or_drop_spoofed_dims(tmp_path):
    (get_hermes_home() / "config.yaml").write_text("cards:\n  enabled: true\n", encoding="utf-8")
    invalidate_check_fn_cache()
    try:
        pic1 = _make_png(tmp_path / "one.png", size=(640, 480))
        pic2 = _make_rotated_jpg(tmp_path / "two.jpg", size=(800, 400), orientation=6)
        link_img = _make_png(tmp_path / "preview.png", size=(1200, 630))
        missing = tmp_path / "missing.png"

        from tools.cards.normalize import normalize_card
        from tui_gateway.session_stream_cut import _carry_card
        from utils.image_probe import collect_card_image_dimensions, enrich_card_image_dimensions

        # Core normalize_card must NOT rewrite show_card arguments with dimensions.
        gallery = {
            "kind": "gallery",
            "title": "Photos",
            "data": {"images": [{"file": str(pic1)}, {"file": str(pic2), "caption": "rotated"}]},
        }
        assert normalize_card(gallery) is gallery
        assert "width" not in gallery["data"]["images"][0]

        compose = {
            "kind": "compose",
            "title": "Hero",
            "alt": "Hero image with inline block",
            "data": {
                "hero": {"type": "image", "file": str(pic1)},
                "blocks": [{"type": "image", "file": str(pic2)}],
            },
        }
        assert normalize_card(compose) is compose
        assert "width" not in compose["data"]["hero"]

        # Core show_card receipt must NOT include image_dimensions.
        link_card = {
            "kind": "link",
            "title": "Article",
            "data": {"url": "https://example.com/post", "image": str(link_img)},
        }
        receipt = json.loads(
            model_tools.handle_function_call(
                "show_card", link_card, "t1", tool_call_id="c-link", session_id="s-1", turn_id="turn-dim"
            )
        )
        assert receipt["ok"] is True
        assert "image_dimensions" not in receipt

        # Model-supplied spoofed dimensions are ALWAYS overwritten by probed dims, or dropped if unprobeable.
        spoofed_gallery = {
            "kind": "gallery",
            "title": "Spoofed",
            "data": {
                "images": [
                    {"file": str(pic1), "width": 9999, "height": 1},
                    {"file": str(missing), "width": 7777, "height": 2},
                ]
            },
        }
        collected = collect_card_image_dimensions(spoofed_gallery)
        assert collected == {str(pic1): {"width": 640, "height": 480}}

        changed = enrich_card_image_dimensions(spoofed_gallery)
        assert changed is True
        assert spoofed_gallery["data"]["images"][0]["width"] == 640
        assert spoofed_gallery["data"]["images"][0]["height"] == 480
        assert "width" not in spoofed_gallery["data"]["images"][1]
        assert "height" not in spoofed_gallery["data"]["images"][1]

        # _carry_card overwrites spoofed dims and drops unprobeable spoofed dims too.
        part = {"kind": "tool", "tool_id": "t-spoof", "name": "show_card", "status": "running"}
        _carry_card(
            part,
            {
                "args": {
                    "kind": "compose",
                    "title": "Spoofed live",
                    "alt": "Spoofed",
                    "data": {
                        "hero": {"type": "image", "file": str(pic2), "width": 12, "height": 34},
                        "blocks": [{"type": "image", "file": str(missing), "width": 56, "height": 78}],
                    },
                }
            },
        )
        assert part["card"]["data"]["hero"]["width"] == 400
        assert part["card"]["data"]["hero"]["height"] == 800
        assert "width" not in part["card"]["data"]["blocks"][0]
        assert "height" not in part["card"]["data"]["blocks"][0]
    finally:
        invalidate_check_fn_cache()


def test_stream_carry_card_enriches_card_image_dimensions(tmp_path):
    from tui_gateway.session_stream_cut import _carry_card

    pic = _make_png(tmp_path / "hero.png", size=(500, 300))
    part = {"kind": "tool", "tool_id": "t1", "name": "show_card", "status": "running"}
    _carry_card(
        part,
        {
            "args": {
                "kind": "gallery",
                "title": "Live",
                "data": {"images": [{"file": str(pic)}]},
            }
        },
    )
    assert part["card"]["data"]["images"][0]["width"] == 500
    assert part["card"]["data"]["images"][0]["height"] == 300


def test_p3_2_carry_card_keeps_sizes_that_already_match_probe(tmp_path):
    from tui_gateway.session_stream_cut import _carry_card

    pic = _make_png(tmp_path / "exact.png", size=(300, 200))
    part = {"kind": "tool", "tool_id": "t-exact", "name": "show_card", "status": "running"}
    _carry_card(
        part,
        {
            "args": {
                "kind": "gallery",
                "title": "Exact",
                "data": {"images": [{"file": str(pic), "width": 300, "height": 200}]},
            }
        },
    )
    assert part["card"]["data"]["images"][0]["width"] == 300
    assert part["card"]["data"]["images"][0]["height"] == 200


def test_display_and_history_projections_emit_cached_image_dimensions(tmp_path, monkeypatch):
    from hermes_cli.web_routers.session_display import project_display_rows
    from hermes_cli.web_routers.sessions import _project_for_display
    from tui_gateway import server as gw_server

    media_img = _make_png(tmp_path / "delivered.png", size=(1024, 768))
    attach_img = _make_png(tmp_path / "attached.png", size=(600, 400))
    card_img = _make_png(tmp_path / "card.png", size=(512, 256))
    secret_env = tmp_path / ".env"
    secret_env.write_text("SECRET=1\n")

    raw_messages = [
        {
            "id": 1,
            "role": "user",
            "content": f"look at @image:{attach_img}",
            "display_metadata": {"attachments": [{"path": str(attach_img), "name": "attached.png"}]},
            "timestamp": 1700000001,
        },
        {
            "id": 2,
            "role": "assistant",
            "content": f"Here is the render.\nMEDIA:{media_img}\nMEDIA:{secret_env}",
            "tool_calls": [
                {
                    "id": "tc-card",
                    "type": "function",
                    "function": {
                        "name": "show_card",
                        "arguments": json.dumps(
                            {"kind": "gallery", "title": "G", "data": {"images": [{"file": str(card_img)}]}}
                        ),
                    },
                }
            ],
            "timestamp": 1700000002,
        },
        {
            "id": 3,
            "role": "tool",
            "tool_call_id": "tc-card",
            "tool_name": "show_card",
            "content": json.dumps({"ok": True, "card_id": "tc-card", "alt": "G"}),
            "timestamp": 1700000003,
        },
    ]

    projected = _project_for_display(raw_messages, home=tmp_path, inline_images=False)
    displayed = project_display_rows(projected)
    assert displayed[0]["display_metadata"]["attachments"][0]["width"] == 600
    assert displayed[0]["display_metadata"]["attachments"][0]["height"] == 400
    assert displayed[0]["image_dimensions"] == {str(attach_img): {"width": 600, "height": 400}}
    assert displayed[1]["image_dimensions"][str(media_img)] == {"width": 1024, "height": 768}
    assert displayed[1]["image_dimensions"][str(card_img)] == {"width": 512, "height": 256}
    assert str(secret_env) not in displayed[1]["image_dimensions"]

    # Second read with unchanged files hits stat cache: must NOT open any image file
    orig_open = os.open

    def _forbid_image_open(path, *args, **kwargs):
        if str(path) in {str(media_img), str(attach_img), str(card_img)}:
            raise AssertionError(f"cache miss re-opened {path}")
        return orig_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", _forbid_image_open)
    projected_cached = _project_for_display(raw_messages, home=tmp_path, inline_images=False)
    assert projected_cached[1]["image_dimensions"][str(media_img)] == {"width": 1024, "height": 768}

    # Opt-in WS history projection carries image_dimensions & card image sizes (and stays cached!)
    ws_msgs = gw_server._history_to_messages(
        raw_messages, profile_home=tmp_path, image_urls=False, image_dimensions=True,
    )
    user_msg = next(m for m in ws_msgs if m["role"] == "user")
    asst_msg = next(m for m in ws_msgs if m["role"] == "assistant")
    tool_msg = next(m for m in ws_msgs if m["role"] == "tool")
    assert user_msg["display_metadata"]["attachments"][0]["width"] == 600
    assert user_msg["image_dimensions"] == {str(attach_img): {"width": 600, "height": 400}}
    assert asst_msg["image_dimensions"][str(media_img)] == {"width": 1024, "height": 768}
    assert tool_msg["args"]["data"]["images"][0]["width"] == 512
    assert tool_msg["args"]["data"]["images"][0]["height"] == 256

    # Modifying the image file invalidates the cache on next read
    monkeypatch.undo()
    _make_png(media_img, size=(200, 150))
    os.utime(media_img, ns=(media_img.stat().st_atime_ns, media_img.stat().st_mtime_ns + 1_000_000_000))
    projected_updated = _project_for_display(raw_messages, home=tmp_path, inline_images=False)
    assert projected_updated[1]["image_dimensions"][str(media_img)] == {"width": 200, "height": 150}


def test_p1_1_extract_text_image_paths_skips_long_line_and_caps_paths(tmp_path):
    from utils.image_probe import _extract_text_image_paths

    # Fable's exact quadratic-regex repro: 2,000 MEDIA:/... tags without image ext on one ~38 KB line.
    long_line = " ".join(f"MEDIA:/tmp/noext_{i:04d}" for i in range(2000))
    assert len(long_line) > 4400
    t0 = time.perf_counter()
    found = _extract_text_image_paths(long_line)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert found == []
    assert elapsed_ms < 50.0, f"2,000-tag line took {elapsed_ms:.1f}ms (budget < 50ms)"

    # Cap at 32 paths per message across short lines.
    many_lines = "\n".join(f"MEDIA:/tmp/img_{i}.png" for i in range(50))
    capped = _extract_text_image_paths(many_lines)
    assert len(capped) == 32

    # P3-3: 25 lines of ~4,399 chars (~110 KB) of non-image MEDIA: tags must stay under 50 ms
    # because every regex match counts toward _MAX_TAGS_EXAMINED (64), not just image paths.
    near_cap_line = " ".join(f"MEDIA:/tmp/noext_{i:04d}" for i in range(200))
    assert 4300 <= len(near_cap_line) <= 4400
    multi_line_110kb = "\n".join(near_cap_line for _ in range(25))
    t1 = time.perf_counter()
    found_multi = _extract_text_image_paths(multi_line_110kb)
    elapsed_multi_ms = (time.perf_counter() - t1) * 1000.0
    assert found_multi == []
    assert elapsed_multi_ms < 50.0, f"25-line (110 KB) non-image tags took {elapsed_multi_ms:.1f}ms (budget < 50ms)"

    # Budget is shared across both MEDIA: and @image:/@file: regexes.
    mixed_non_images = "\n".join(
        [f"MEDIA:/tmp/noext_{i}" for i in range(40)]
        + [f"@file:/tmp/noext_{i}.txt" for i in range(30)]
        + ["MEDIA:/tmp/after_cap.png"]
    )
    assert _extract_text_image_paths(mixed_non_images) == []


def test_p1_2_default_history_and_display_projection_do_not_probe(tmp_path, monkeypatch):
    from gateway.session_controls import display_projection
    from tui_gateway import server as gw_server
    from utils import image_probe

    img = _make_png(tmp_path / "pic.png", size=(300, 200))
    raw_messages = [
        {"id": 1, "role": "assistant", "content": f"MEDIA:{img}", "timestamp": 1700000001},
    ]

    def _forbid_probe(*args, **kwargs):
        raise AssertionError("default projection must not probe image dimensions")

    monkeypatch.setattr(image_probe, "probe_image_dimensions", _forbid_probe)

    default_ws = gw_server._history_to_messages(raw_messages, profile_home=tmp_path, image_urls=False)
    assert len(default_ws) == 1
    assert "image_dimensions" not in default_ws[0]

    default_dp = display_projection(raw_messages, str(tmp_path), image_urls=False)
    assert len(default_dp) == 1
    assert "image_dimensions" not in default_dp[0]

    # Opt-in display_projection(image_dimensions=True) DOES enrich (used by off-loop stored reads).
    monkeypatch.undo()
    opt_in_dp = display_projection(raw_messages, str(tmp_path), image_urls=False, image_dimensions=True)
    assert opt_in_dp[0]["image_dimensions"] == {str(img): {"width": 300, "height": 200}}
