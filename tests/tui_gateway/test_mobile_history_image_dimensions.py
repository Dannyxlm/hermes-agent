"""Regression tests for phone history image dimensions via mobile.open / _mobile_history_page."""

import json

import pytest
from PIL import Image

from hermes_state import SessionDB
from tui_gateway import server, server_requests
from tui_gateway.transport import bind_transport, reset_transport


class _StubPeer:
    def __init__(self):
        self.frames = []

    def write(self, frame):
        self.frames.append(frame)
        return True

    def close(self):
        pass


@pytest.fixture
def mobile_env(tmp_path, monkeypatch):
    server_requests.reset_for_tests()
    home = tmp_path / ".hermes"
    (home / "profiles" / "ops").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr("hermes_cli.profiles._get_wrapper_dir", lambda: tmp_path / "wrappers")
    monkeypatch.setattr(server, "_hermes_home", home)
    monkeypatch.setattr(server, "_sessions", {})
    for path, sid in ((home, "root"), (home / "profiles" / "ops", "ops-root")):
        with SessionDB(db_path=path / "state.db") as db:
            db.create_session(sid, "desktop")
            db.set_session_title(sid, "Bot Chat")
    launch_db = SessionDB(db_path=home / "state.db")
    monkeypatch.setattr(server, "_get_db", lambda: launch_db)

    def _hydration(sid, key, db, *, close_db=False, **_kwargs):
        if close_db:
            db.close()
        server._sessions[sid]["resume_hydrating"] = False
        server._sessions[sid]["resume_history_ready"].set()

    monkeypatch.setattr(server, "_schedule_resume_hydration", _hydration)
    monkeypatch.setattr(server, "_schedule_session_cap_enforcement", lambda: None)
    monkeypatch.setattr(server, "_enable_gateway_prompts", lambda: None)
    peer = _StubPeer()
    token = bind_transport(peer)
    try:
        yield home
    finally:
        reset_transport(token)
        launch_db.close()


def _make_png(path, size):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (10, 20, 30)).save(path, format="PNG")
    return str(path)


def _card_call(call_id, file_path, **extra):
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": "show_card",
            "arguments": json.dumps({
                "kind": "gallery",
                "title": "G",
                "data": {"images": [{"file": file_path, **extra}]},
            }),
        },
    }


def test_p3_1_mobile_open_history_enriches_mixed_media_text_and_show_card(mobile_env, tmp_path):
    media_img = _make_png(tmp_path / "media.png", (300, 200))
    card_img = _make_png(tmp_path / "card.png", (640, 480))
    ops_db_path = mobile_env / "profiles" / "ops" / "state.db"

    with SessionDB(db_path=ops_db_path) as db:
        db.append_message("ops-root", "user", "hi", timestamp=100)
        db.append_message("ops-root", "assistant", f"Here\nMEDIA:{media_img}", timestamp=101)
        db.append_message(
            "ops-root",
            "assistant",
            "",
            tool_calls=[_card_call("c1", card_img, width=9999, height=1)],
            timestamp=102,
        )
        db.append_message("ops-root", "tool", '{"ok": true}', tool_name="show_card", tool_call_id="c1", timestamp=103)
        db.append_message(
            "ops-root",
            "assistant",
            f"both MEDIA:{media_img}",
            tool_calls=[_card_call("c2", card_img)],
            timestamp=104,
        )
        db.append_message(
            "ops-root",
            "assistant",
            "plain with tool",
            tool_calls=[{"id": "c3", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}],
            timestamp=105,
        )

    response = server.handle_request({
        "id": "mobile-history-test",
        "method": "mobile.open",
        "params": {"profile": "ops", "canonical_root_id": "ops-root", "limit": 20},
    })
    assert "result" in response, response
    messages = response["result"]["history"]["messages"]
    by_text = {m.get("text"): m for m in messages if m.get("role") == "assistant"}

    # Text-only MEDIA: row
    assert by_text[f"Here\nMEDIA:{media_img}"]["image_dimensions"] == {
        media_img: {"width": 300, "height": 200},
    }
    # Card-only assistant row (spoofed 9999x1 overwritten by probed 640x480)
    assert by_text[""]["image_dimensions"] == {
        card_img: {"width": 640, "height": 480},
    }
    # Mixed row with BOTH MEDIA: text AND show_card tool_call gets BOTH dimensions
    assert by_text[f"both MEDIA:{media_img}"]["image_dimensions"] == {
        media_img: {"width": 300, "height": 200},
        card_img: {"width": 640, "height": 480},
    }
    # Non-card tool call without images has no image_dimensions
    assert "image_dimensions" not in by_text["plain with tool"]
