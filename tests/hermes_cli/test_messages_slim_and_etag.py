"""Regression contracts for Track 1B B2: slim /messages pages, valid-JSON preview, preserve list, F5 delta+preview, and weak body-hash ETag 304."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from persistence.conversation.messages import NewMessage, WHOLE_CARD_TOOL_NAMES
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_read import transcript_rows
from tests.fixtures.storage_seed import seed_session


def _append(store, session_id: str, messages: list[dict]) -> None:
    store.messages.append_batch(session_id, [NewMessage.from_live(m) for m in messages])


@pytest.fixture
def slim_client(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    from hermes_cli.web_routers.sessions import manage_router

    app = FastAPI()
    app.include_router(manage_router)
    with open_persistence(profile_scope(home=home)) as db:
        seed_session(db, "slim-sess", "desktop")
        seed_session(db, "other-sess", "desktop")
        with TestClient(app) as client:
            yield db, client, home


def test_preserve_list_protects_cards_dannyos_pills_vault_media_and_diffs_in_args_and_results(slim_client):
    """show_card, all WHOLE_CARD_TOOL_NAMES, DannyOS task/focus pills, browser_vault_fill receipts,
    MEDIA:/"media"/"screenshot_path" outputs, and path/file_path/diff evidence stay 100% intact."""
    db, client, _ = slim_client
    pad = "Z" * 2500
    assert "show_card" in WHOLE_CARD_TOOL_NAMES
    assert "browser_vault_fill" in WHOLE_CARD_TOOL_NAMES

    preserved_cases = [
        ("c-card", "show_card", {"kind": "compose", "body": pad}, json.dumps({"ok": True, "card_body": pad})),
        ("c-vault", "browser_vault_fill", {"kind": "payment", "receipt": pad}, json.dumps({"ok": True, "payment_receipt": pad})),
        ("c-dtask", "dannyos_tasks_list", {"filter": pad}, json.dumps({"tasks": [{"id": "t1", "title": pad}]})),
        ("c-dfocus", "mcp__dannyos__focus_update", {"note": pad}, json.dumps({"focus": [{"id": "f1", "detail": pad}]})),
        ("c-patch", "patch", {"path": "src/app.py", "patch": f"+{pad}"}, json.dumps({"ok": True, "diff": f"+{pad}"})),
        ("c-write", "write_file", {"path": "src/new.py", "content": pad}, json.dumps({"ok": True, "inline_diff": f"+{pad}"})),
        ("c-edit", "edit_file", {"path": "src/edit.py", "old_string": pad, "new_string": pad}, json.dumps({"ok": True, "diff": f"-{pad}"})),
        ("c-media-tag", "custom_tool", {"prompt": f"MEDIA:/tmp/a.png {pad}"}, json.dumps({"note": f"MEDIA:/tmp/a.png {pad}"})),
        ("c-media-key", "custom_tool2", {"media": f"/tmp/{pad}.png"}, json.dumps({"media": f"/tmp/{pad}.png", "ok": True})),
        ("c-shot-key", "custom_tool3", {"screenshot_path": f"/tmp/{pad}.png"}, json.dumps({"screenshot_path": f"/tmp/{pad}.png", "ok": True})),
    ]

    _append(db, "slim-sess", [
        {"role": "user", "content": "exercise preserve list"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
                for cid, name, args, _ in preserved_cases
            ],
        },
        *[
            {"role": "tool", "content": result, "tool_call_id": cid, "tool_name": name}
            for cid, name, _, result in preserved_cases
        ],
    ])

    resp = client.get(
        "/api/sessions/slim-sess/messages?display_only=true&tool_preview_chars=400&tool_arg_preview_chars=400"
    )
    assert resp.status_code == 200
    msgs = resp.json()["messages"]
    asst = next(m for m in msgs if m["role"] == "assistant")
    assert "tool_calls_truncated" not in asst
    calls_by_id = {tc["id"]: tc for tc in asst["tool_calls"]}
    results_by_id = {m["tool_call_id"]: m for m in msgs if m["role"] == "tool"}

    for cid, name, expected_args, expected_result in preserved_cases:
        tc = calls_by_id[cid]
        assert json.loads(tc["function"]["arguments"]) == expected_args, f"{name} args were corrupted"
        assert "arguments_truncated" not in tc, f"{name} args should not be marked truncated"
        res = results_by_id[cid]
        assert res["content"] == expected_result, f"{name} result was corrupted"
        assert "content_truncated" not in res, f"{name} result should not be marked truncated"


def test_valid_json_per_field_arg_and_result_slimming_preserves_markers_paths_and_expansion(slim_client):
    """Generic tools cap long strings inside valid JSON, preserve paths/status/markers through
    session_display.py's allowlist, leave Desktop/3.31.2 untouched when not opted in, and expand via /messages/{id}."""
    db, client, _ = slim_client
    long_path = "/workspace/" + ("deep_dir/" * 60) + "target.py"
    long_cmd = "python3 -c '" + ("A" * 2000) + "' # END_CMD"
    long_json_result = json.dumps({
        "status": "error",
        "ok": False,
        "exit_code": 2,
        "path": long_path,
        "detail": "D" * 2000 + "END_DETAIL",
    })
    long_unknown_json = json.dumps({"custom_blob": "B" * 2000})

    _append(db, "slim-sess", [
        {"role": "user", "content": "run custom tools"},
        {
            "role": "assistant",
            "content": "Running checks.",
            "reasoning": "R" * 1500,
            "reasoning_details": [
                {"type": "thinking", "thinking": "R" * 1500, "signature": "SIG" * 400, "projection": "PROJ", "data": "DATA"}
            ],
            "tool_calls": [
                {
                    "id": "c-term",
                    "type": "function",
                    "function": {
                        "name": "terminal",
                        "arguments": json.dumps({
                            "command": long_cmd,
                            "path": long_path,
                            "file_path": long_path,
                            "paths": [long_path],
                            "edits": [{"path": long_path, "note": "N" * 1500}],
                        }),
                    },
                },
                {
                    "id": "c-unk",
                    "type": "function",
                    "function": {"name": "custom_analyzer", "arguments": '{"query":"' + ("Q" * 1500) + '"}'},
                },
            ],
        },
        {"role": "tool", "content": long_json_result, "tool_call_id": "c-term", "tool_name": "custom_analyzer"},
        {"role": "tool", "content": long_unknown_json, "tool_call_id": "c-unk", "tool_name": "custom_blob_tool"},
    ])

    # Desktop / shipped 3.31.2 (no tool_arg_preview_chars, no omit_reasoning): arguments & reasoning stay whole!
    legacy = client.get("/api/sessions/slim-sess/messages?display_only=true&tool_preview_chars=400").json()
    legacy_asst = next(m for m in legacy["messages"] if m["role"] == "assistant")
    assert "tool_calls_truncated" not in legacy_asst
    assert json.loads(legacy_asst["tool_calls"][0]["function"]["arguments"])["command"] == long_cmd
    assert legacy_asst["reasoning"] == "R" * 1500
    assert "reasoning_details" not in legacy_asst  # duplicate dropped when reasoning is readable
    # Truncation markers MUST survive session_display.py's allowlist even on display_only=true!
    legacy_tool = next(m for m in legacy["messages"] if m.get("tool_call_id") == "c-term")
    assert legacy_tool["content_truncated"] is True
    assert legacy_tool["content_chars"] == len(long_json_result)
    assert legacy_tool["content_bytes"] == len(long_json_result.encode("utf-8"))

    # Slim 3.31.3 opt-in (tool_preview_chars + tool_arg_preview_chars + omit_reasoning=1)
    slim = client.get(
        "/api/sessions/slim-sess/messages?display_only=true&tool_preview_chars=400&tool_arg_preview_chars=400&omit_reasoning=1"
    ).json()
    asst = next(m for m in slim["messages"] if m["role"] == "assistant")
    assert asst["tool_calls_truncated"] is True
    assert asst["_reasoning_chars"] == 1500
    assert asst["reasoning_omitted"] is True
    assert "reasoning" not in asst and "reasoning_details" not in asst

    tc_term = asst["tool_calls"][0]
    assert tc_term["arguments_truncated"] is True
    assert tc_term["source_message_id"] == asst["id"]
    parsed_args = json.loads(tc_term["function"]["arguments"])  # MUST remain valid JSON!
    assert len(parsed_args["command"]) == 400
    assert "END_CMD" not in parsed_args["command"]
    assert parsed_args["path"] == long_path
    assert parsed_args["file_path"] == long_path
    assert parsed_args["paths"] == [long_path]
    assert parsed_args["edits"][0]["path"] == long_path
    assert len(parsed_args["edits"][0]["note"]) == 400

    # Generic JSON tool result remains valid JSON preserving status/ok/exit_code/path!
    res_term = next(m for m in slim["messages"] if m.get("tool_call_id") == "c-term")
    assert res_term["content_truncated"] is True
    parsed_res = json.loads(res_term["content"])
    assert parsed_res["status"] == "error"
    assert parsed_res["ok"] is False
    assert parsed_res["exit_code"] == 2
    assert parsed_res["path"] == long_path
    assert len(parsed_res["detail"]) == 400

    # Unknown-key JSON result still stays valid JSON (never raw-sliced broken JSON!).
    res_unk = next(m for m in slim["messages"] if m.get("tool_call_id") == "c-unk")
    assert res_unk["content_truncated"] is True
    parsed_unk = json.loads(res_unk["content"])
    assert parsed_unk["_truncated"] is True

    # Expanding both the assistant row and tool result row via /messages/{id} restores full content.
    full_asst = client.get(f"/api/sessions/slim-sess/messages/{asst['id']}").json()["message"]
    assert json.loads(full_asst["tool_calls"][0]["function"]["arguments"])["command"] == long_cmd
    assert full_asst["reasoning"] == "R" * 1500
    full_tool = client.get(f"/api/sessions/slim-sess/messages/{res_term['id']}").json()["message"]
    assert full_tool["content"] == long_json_result


def test_f5_delta_append_and_reset_support_slim_previews_and_body_hash_etag_304(slim_client):
    """tool_preview_chars + tool_arg_preview_chars + omit_reasoning work with F5 return_cursor,
    append, and reset paths; weak-comparable body-hash ETag returns 304 and ignores unrelated DB writes."""
    db, client, _ = slim_client
    big_out = json.dumps({"output": "O" * 3000 + "END_OUT", "exit_code": 0})
    _append(db, "slim-sess", [
        {"role": "user", "content": "turn 1"},
        {
            "role": "assistant",
            "content": "working",
            "reasoning": "thinking hard " * 100,
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": json.dumps({"command": "X" * 1200})}}
            ],
        },
        {"role": "tool", "content": big_out, "tool_call_id": "c1", "tool_name": "terminal"},
        {"role": "assistant", "content": "done 1"},
    ])

    base_url = (
        "/api/sessions/slim-sess/messages?display_only=true&return_cursor=true"
        "&tool_preview_chars=400&tool_arg_preview_chars=400&omit_reasoning=1"
    )
    r1 = client.get(base_url)
    assert r1.status_code == 200
    etag1 = r1.headers.get("etag")
    assert etag1 and etag1.startswith('"')
    assert r1.headers.get("cache-control") == "no-cache"
    body1 = r1.json()
    assert body1["history_cursor"] and body1["tip_row_id"]
    tool1 = next(m for m in body1["messages"] if m["role"] == "tool")
    assert tool1["content_truncated"] is True
    assert "END_OUT" not in tool1["content"]

    # Exact ETag AND weak W/ ETag (nginx gzip proxy rewrite) both return 304!
    assert client.get(base_url, headers={"If-None-Match": etag1}).status_code == 304
    assert client.get(base_url, headers={"If-None-Match": f"W/{etag1}"}).status_code == 304
    assert client.get(base_url, headers={"If-None-Match": f'"other", W/{etag1}'}).status_code == 304

    # Unrelated write to another session in the SAME state.db MUST still return 304 (body-hash ETag, NOT DB-version!).
    _append(db, "other-sess", [{"role": "user", "content": "noise in other chat"}])
    assert client.get(base_url, headers={"If-None-Match": f"W/{etag1}"}).status_code == 304

    # Different preview shape yields a DIFFERENT ETag (never collides with full page!).
    full_url = "/api/sessions/slim-sess/messages?display_only=true&return_cursor=true"
    r_full = client.get(full_url, headers={"If-None-Match": etag1})
    assert r_full.status_code == 200
    assert r_full.headers["etag"] != etag1

    # Append a new turn with a large tool output and fetch F5 delta append with slim previews!
    big_out_2 = json.dumps({"output": "N" * 3000 + "END_OUT_2", "exit_code": 0})
    _append(db, "slim-sess", [
        {"role": "user", "content": "turn 2"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c2", "type": "function", "function": {"name": "terminal", "arguments": json.dumps({"command": "Y" * 1200})}}
            ],
        },
        {"role": "tool", "content": big_out_2, "tool_call_id": "c2", "tool_name": "terminal"},
        {"role": "assistant", "content": "done 2"},
    ])
    # Baseline URL now returns 200 with a new ETag.
    r_after = client.get(base_url, headers={"If-None-Match": etag1})
    assert r_after.status_code == 200 and r_after.headers["etag"] != etag1

    # F5 append path shapes both tool output AND arguments!
    delta_url = (
        f"/api/sessions/slim-sess/messages?display_only=true"
        f"&after_row_id={body1['tip_row_id']}&have_cursor={body1['history_cursor']}"
        f"&tool_preview_chars=400&tool_arg_preview_chars=400&omit_reasoning=1"
    )
    r_delta = client.get(delta_url)
    assert r_delta.status_code == 200
    delta_body = r_delta.json()
    assert delta_body["delta_status"] == "append"
    delta_tool = next(m for m in delta_body["messages"] if m["role"] == "tool")
    assert delta_tool["content_truncated"] is True
    assert "END_OUT_2" not in delta_tool["content"]
    delta_asst = next(m for m in delta_body["messages"] if m.get("tool_calls"))
    assert delta_asst["tool_calls_truncated"] is True
    assert len(json.loads(delta_asst["tool_calls"][0]["function"]["arguments"])["command"]) == 400

    # F5 reset path (mismatched cursor) ALSO shapes slim previews cleanly!
    bad_cursor = "0" * 64
    reset_url = (
        f"/api/sessions/slim-sess/messages?display_only=true"
        f"&after_row_id={body1['tip_row_id']}&have_cursor={bad_cursor}"
        f"&tool_preview_chars=400&tool_arg_preview_chars=400&omit_reasoning=1"
    )
    r_reset = client.get(reset_url)
    assert r_reset.status_code == 200
    reset_body = r_reset.json()
    assert reset_body["delta_status"] == "reset"
    reset_tools = [m for m in reset_body["messages"] if m["role"] == "tool"]
    assert len(reset_tools) == 2 and all(m["content_truncated"] is True for m in reset_tools)


def test_leading_whitespace_json_object_and_array_stay_valid_json_in_preview(slim_client):
    """P3: leading newline/tab/CR whitespace before JSON '{' or '[' stays valid JSON (never raw-sliced)."""
    from tests.contracts._reference.conversation._tool_preview import apply_tool_preview_python

    db, client, _ = slim_client
    ws_term_obj = "\n\t\r " + json.dumps({"output": "T" * 1500 + "END_T", "exit_code": 0})
    ws_generic_obj = "\t\n" + json.dumps({"status": "ok", "path": "/repo/a.py", "detail": "D" * 1500 + "END_D"})
    ws_json_arr = "\n\t " + json.dumps([{"item": "A" * 800}, {"item": "B" * 800}])

    _append(db, "slim-sess", [
        {"role": "user", "content": "leading whitespace json"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c-ws-term", "type": "function", "function": {"name": "terminal", "arguments": "{}"}},
                {"id": "c-ws-gen", "type": "function", "function": {"name": "custom_tool", "arguments": "{}"}},
                {"id": "c-ws-arr", "type": "function", "function": {"name": "custom_list", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "content": ws_term_obj, "tool_call_id": "c-ws-term", "tool_name": "terminal"},
        {"role": "tool", "content": ws_generic_obj, "tool_call_id": "c-ws-gen", "tool_name": "custom_tool"},
        {"role": "tool", "content": ws_json_arr, "tool_call_id": "c-ws-arr", "tool_name": "custom_list"},
    ])

    resp = client.get("/api/sessions/slim-sess/messages?display_only=true&tool_preview_chars=400")
    assert resp.status_code == 200
    by_id = {m["tool_call_id"]: m for m in resp.json()["messages"] if m["role"] == "tool"}
    ref_by_id = {
        m["tool_call_id"]: m
        for m in apply_tool_preview_python(transcript_rows(db, "slim-sess"), limit=400)
        if m["role"] == "tool"
    }

    # Terminal JSON with leading \n\t\r stays valid JSON with exit_code preserved.
    parsed_term = json.loads(by_id["c-ws-term"]["content"])
    assert parsed_term["exit_code"] == 0
    assert len(parsed_term["output"]) == 400
    assert parsed_term == json.loads(ref_by_id["c-ws-term"]["content"])

    # Generic JSON object with leading \t\n stays valid JSON with status & path preserved.
    parsed_gen = json.loads(by_id["c-ws-gen"]["content"])
    assert parsed_gen["status"] == "ok"
    assert parsed_gen["path"] == "/repo/a.py"
    assert len(parsed_gen["detail"]) == 400
    assert parsed_gen == json.loads(ref_by_id["c-ws-gen"]["content"])

    # Leading-whitespace JSON array stays valid JSON (wrapped preview + _truncated=True), never raw-sliced.
    parsed_arr = json.loads(by_id["c-ws-arr"]["content"])
    assert parsed_arr["_truncated"] is True
    assert len(parsed_arr["preview"]) == 400
    assert parsed_arr == json.loads(ref_by_id["c-ws-arr"]["content"])
