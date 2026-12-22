"""Tests for Opus 5.6 §0 #6 optional approval diff payload fields, redaction, TOCTOU, and push exclusion."""

from __future__ import annotations

import json

from agent.delegation_context import delegated_child_context
from approval import context as approval_context, gate as approval
from tests.tui_gateway.test_human_input_push import (  # noqa: PLC0414 - pytest fixtures
    ask,
    enrolled as enrolled,
    mobile_home as mobile_home,
    peer as peer,
    pending_jobs,
    push_service as push_service,
)
from tools.approval_diff import (
    MAX_DIFF_BYTES,
    MAX_DIFF_LINES,
    finalize_diff,
    sanitize_approval_diff_fields,
)
from tools.file_tools import patch_tool, write_file_tool
from tui_gateway import server, server_requests as sr
from tui_gateway.contracts.server_requests import ApprovalRequestParams
from tui_gateway.human_input import safe_params


def _setup_gateway_approval(monkeypatch, tmp_path, *, frames=None):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    (tmp_path / "hermes").mkdir(exist_ok=True)
    monkeypatch.setattr(server, "_sessions", {"runtime": {"session_key": "owner"}})
    monkeypatch.setattr(approval, "_gateway_queues", {})
    monkeypatch.setattr(approval, "_gateway_notify_cbs", {})
    monkeypatch.setattr(approval_context, "get_current_session_key", lambda default="default": "owner")
    monkeypatch.setattr(approval_context, "_is_gateway_approval_context", lambda: True)
    sr.reset_for_tests()
    out = frames if frames is not None else []
    monkeypatch.setattr(sr, "_write", out.append)
    monkeypatch.setattr(sr, "_emit", lambda *a: None)
    monkeypatch.setattr(sr, "_answerable", lambda sid: True)
    return out


def test_write_file_protected_instruction_emits_diff_and_matches_rest_pending(tmp_path, monkeypatch):
    """write_file on AGENTS.md populates tool_name, change, paths, diff, counts, reason, requester,
    keeps legacy command/description intact, and sends identical fields over WS and REST pending."""
    frames = _setup_gateway_approval(monkeypatch, tmp_path)
    target = tmp_path / "AGENTS.md"
    target.write_text("Keep replies short.\nAsk before every edit.\n")

    captured = []

    def notify(data):
        captured.append(dict(data))
        server._emit_approval_request("runtime", data)
        req = sr.open_requests("runtime")[-1]
        # Verify WS frame and REST scoped_pending carry identical diff/context fields.
        pending = sr.scoped_pending("runtime", profile_home=req["params"].get("profile_home") or str((tmp_path / "hermes").resolve()))
        assert len(pending) == 1
        ws_params = frames[-1]["params"]
        rest_params = pending[0]["params"]
        for field in ("tool_name", "change", "paths", "diff", "diff_truncated", "additions", "deletions", "reason", "requester"):
            assert ws_params.get(field) == rest_params.get(field), field
        sr.resolve_response({"id": req["id"], "result": {"choice": "once"}})

    approval.register_gateway_notify("owner", notify)
    try:
        # Mark read baseline so write_file proceeds past stale-overwrite check after approval.
        from tools.file_tools import read_file_tool
        read_file_tool(str(target), task_id="t-diff")
        req_meta = {"kind": "subagent", "profile": "iris", "name": "Iris", "task": "Tidy the Orchard docs"}
        with delegated_child_context("child-1", requester=req_meta):
            res = json.loads(write_file_tool(
                str(target),
                "Keep replies short.\nAsk before edits outside the task.\nAdded line.\n",
                task_id="t-diff",
            ))
    finally:
        approval.unregister_gateway_notify("owner")
        sr.cancel()
        sr.reset_for_tests()

    assert not res.get("error"), res
    assert len(captured) == 1
    ws = frames[-1]["params"]
    model = ApprovalRequestParams.model_validate(ws)
    assert model.tool_name == "write_file"
    assert model.change == "edit"
    assert model.paths and model.paths[0].endswith("AGENTS.md")
    assert model.diff is not None
    assert "-Ask before every edit." in model.diff
    assert "+Ask before edits outside the task." in model.diff
    assert model.diff_truncated is False
    assert model.additions == 2
    assert model.deletions == 1
    assert model.reason == "This file steers future agents, so it always asks."
    assert model.requester is not None
    assert model.requester.model_dump(exclude_none=True) == req_meta
    # Backward compatibility with 3.30.5 clients.
    assert model.command == "<write to AGENTS.md>"
    assert model.allow_permanent is False
    assert model.allow_session is False


def test_patch_replace_and_new_file_create_emit_expected_change_verb(tmp_path, monkeypatch):
    """Creating a new AGENTS.md emits change='create'; patching an existing one emits change='edit'."""
    frames = _setup_gateway_approval(monkeypatch, tmp_path)
    target = tmp_path / "AGENTS.md"

    def notify(data):
        server._emit_approval_request("runtime", data)
        req = sr.open_requests("runtime")[-1]
        sr.resolve_response({"id": req["id"], "result": {"choice": "once"}})

    approval.register_gateway_notify("owner", notify)
    try:
        res_create = json.loads(write_file_tool(str(target), "Initial rule.\n", task_id="t-create"))
        assert not res_create.get("error"), res_create
        create_params = frames[-1]["params"]
        assert create_params["change"] == "create"
        assert create_params["additions"] == 1
        assert create_params["deletions"] == 0

        res_patch = json.loads(patch_tool(
            path=str(target), old_string="Initial rule.", new_string="Updated rule.", task_id="t-create",
        ))
        assert not res_patch.get("error"), res_patch
        patch_params = frames[-1]["params"]
        assert patch_params["tool_name"] == "patch"
        assert patch_params["change"] == "edit"
        assert "-Initial rule." in patch_params["diff"]
        assert "+Updated rule." in patch_params["diff"]
        assert patch_params["additions"] == 1
        assert patch_params["deletions"] == 1
    finally:
        approval.unregister_gateway_notify("owner")
        sr.cancel()
        sr.reset_for_tests()


def test_diff_redaction_caps_and_fail_closed_omission():
    """Secrets in diffs are redacted, oversized diffs are capped with accurate totals, and
    redactor failure omits the diff completely (never leaking raw text)."""
    secret_diff = (
        "--- a/AGENTS.md\n+++ b/AGENTS.md\n@@ -1 +1 @@\n"
        "-old\n+ANTHROPIC_API_KEY=sk-ant-api03-ABCDEF1234567890ABCDEF1234567890\n"
    )
    redacted, truncated, adds, dels = finalize_diff(secret_diff)
    assert redacted is not None
    assert "sk-ant-api03-ABCDEF1234567890ABCDEF1234567890" not in redacted
    assert truncated is False
    assert (adds, dels) == (1, 1)

    # Line cap (200 lines) preserves true pre-truncation counts.
    huge_lines = "--- a/AGENTS.md\n+++ b/AGENTS.md\n@@ -0,0 +1,260 @@\n" + "".join(f"+line {i}\n" for i in range(260))
    capped, is_trunc, adds, dels = finalize_diff(huge_lines)
    assert capped is not None
    assert is_trunc is True
    assert len(capped.splitlines()) <= MAX_DIFF_LINES
    assert len(capped.encode("utf-8")) <= MAX_DIFF_BYTES
    assert (adds, dels) == (260, 0)

    # Fail-closed when redactor raises: omit diff & diff metadata completely.
    payload = {
        "request_id": "r1",
        "command": "<write to AGENTS.md>",
        "diff": "+RAW_SECRET_VALUE\n",
        "diff_truncated": False,
        "additions": 1,
        "deletions": 0,
    }

    def broken_redactor(_text):
        raise RuntimeError("redactor boom")

    sanitize_approval_diff_fields(payload, redactor=broken_redactor)
    assert "diff" not in payload
    assert "diff_truncated" not in payload
    assert "additions" not in payload
    assert "deletions" not in payload


def test_toctou_disk_change_during_approval_wait_reprompts_with_fresh_diff(tmp_path, monkeypatch):
    """If the target file changes on disk while the human is reviewing the approval prompt,
    the write tool must NOT silently apply over the changed file — it re-asks with a fresh diff."""
    _setup_gateway_approval(monkeypatch, tmp_path)
    target = tmp_path / "AGENTS.md"
    target.write_text("v1 line\n")

    from tools.file_tools import read_file_tool
    read_file_tool(str(target), task_id="t-toctou")

    seen_diffs = []

    def notify(data):
        seen_diffs.append(data.get("diff", ""))
        server._emit_approval_request("runtime", data)
        req = sr.open_requests("runtime")[-1]
        if len(seen_diffs) == 1:
            # Simulate another actor modifying AGENTS.md while waiting for the first tap.
            target.write_text("v2 changed externally\n")
            sr.resolve_response({"id": req["id"], "result": {"choice": "once"}})
        else:
            # Deny the re-prompt so the write stays blocked after seeing the fresh diff.
            sr.resolve_response({"id": req["id"], "result": {"choice": "deny"}})

    approval.register_gateway_notify("owner", notify)
    try:
        res = json.loads(write_file_tool(str(target), "v3 proposed\n", task_id="t-toctou"))
    finally:
        approval.unregister_gateway_notify("owner")
        sr.cancel()
        sr.reset_for_tests()

    assert "BLOCKED" in (res.get("error") or ""), res
    assert len(seen_diffs) == 2
    assert "-v1 line" in seen_diffs[0]
    assert "-v2 changed externally" in seen_diffs[1]
    assert target.read_text() == "v2 changed externally\n"


def test_approval_diff_never_leaks_into_mobile_push_payload(enrolled, push_service):
    """Session frames with diff/paths/reason/requester passing through _mobile_push_capture
    must NEVER write diff content or file paths into push outbox or run_state."""
    sid, _scope, _ = enrolled
    payload = server._approval_request_payload({
        "request_id": "diff-push-1",
        "command": "<write to AGENTS.md>",
        "description": "Write to protected instruction file",
        "tool_name": "write_file",
        "change": "edit",
        "paths": ["~/secret-orchard/AGENTS.md"],
        "diff": "--- a/AGENTS.md\n+++ b/AGENTS.md\n@@ -1 +1 @@\n-OLD_DIFF_SENTINEL\n+NEW_DIFF_SENTINEL\n",
        "diff_truncated": False,
        "additions": 1,
        "deletions": 1,
        "reason": "REASON_DIFF_SENTINEL",
        "requester": {"kind": "subagent", "profile": "iris", "name": "Iris", "task": "TASK_DIFF_SENTINEL"},
        "allow_permanent": False,
        "allow_session": False,
    })
    ask(sid, "approval", payload)
    jobs = pending_jobs(push_service)
    assert jobs, "expected push alert job"
    stored = " ".join(
        str(tuple(row))
        for table in ("outbox", "run_state")
        for row in push_service.store._db.execute(f"SELECT * FROM {table}")
    )
    for sentinel in (
        "OLD_DIFF_SENTINEL",
        "NEW_DIFF_SENTINEL",
        "secret-orchard",
        "REASON_DIFF_SENTINEL",
        "TASK_DIFF_SENTINEL",
    ):
        assert sentinel not in stored, f"{sentinel} leaked into push store"


def test_legacy_approval_payload_without_diff_fields_remains_valid():
    """Backward compatibility: 3.30.5/legacy approval payloads with no new fields validate cleanly."""
    legacy = server._approval_request_payload({
        "request_id": "legacy-1",
        "command": "rm -rf /tmp/demo",
        "description": "Remove temporary demo directory",
        "choices": ["once", "deny"],
    })
    validated = ApprovalRequestParams.model_validate({"session_id": "runtime", **legacy})
    assert validated.diff is None
    assert validated.paths is None
    assert validated.change is None
    assert validated.reason is None
    assert validated.requester is None
    safe = safe_params("approval", {"session_id": "runtime", **legacy})
    assert safe["command"] == "rm -rf /tmp/demo"
    assert "diff" not in safe
