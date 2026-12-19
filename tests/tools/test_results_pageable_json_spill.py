"""Contract tests for pageable multi-line JSON spill files and spill failure handling."""
from __future__ import annotations

import json

import pytest

from tools.results import (
    DEFAULT_MAX_LINE_LENGTH,
    DEFAULT_RESULT_SIZE_CHARS,
    DEFAULT_TURN_BUDGET_CHARS,
    PERSISTED_OUTPUT_TAG,
    BudgetConfig,
    extract_persisted_path,
    get_spillover_dir,
    maybe_persist_tool_result,
)


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    import tools.results as trs

    monkeypatch.setattr(trs, "_spillover_pruned_homes", set())
    yield


def test_mcp_single_line_json_payload_spills_as_pageable_multiline_under_line_clamp():
    items = [
        {"id": i, "slug": f"concepts/topic-{i:04d}", "summary": f"Entry number {i} with searchable facts."}
        for i in range(1_800)
    ]
    inner_json = json.dumps({"ok": True, "items": items}, ensure_ascii=False, separators=(",", ":"))
    assert "\n" not in inner_json
    assert len(inner_json) > 150_000
    envelope = json.dumps({"result": inner_json}, ensure_ascii=False)

    out = maybe_persist_tool_result(
        content=envelope,
        tool_name="mcp_brain_search",
        tool_use_id="tc_single_line_json",
        env=None,
    )
    assert PERSISTED_OUTPUT_TAG in out
    spill_path = extract_persisted_path(out)
    assert spill_path is not None

    spilled = (get_spillover_dir() / "tc_single_line_json.txt").read_text(encoding="utf-8")
    lines = spilled.splitlines()
    assert len(lines) > 1_000
    assert all(len(line) <= DEFAULT_MAX_LINE_LENGTH for line in lines)
    # Lossless round-trip from start to finish.
    assert json.loads(spilled) == {"ok": True, "items": items}


def test_mcp_single_line_json_with_dominant_multiline_body_unwraps_body_and_keeps_metadata():
    body = "# Long Knowledge Page\n\n" + "".join(f"Section {i}: detailed line content here.\n" for i in range(3_500))
    inner_json = json.dumps(
        {"slug": "people/alex", "title": "Alex", "body": body, "tags": ["team", "core"]},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    assert "\n" not in inner_json
    assert len(inner_json) > 120_000
    envelope = json.dumps({"result": inner_json, "_meta": {"source": "store"}}, ensure_ascii=False)

    out = maybe_persist_tool_result(
        content=envelope,
        tool_name="mcp_brain_get_page",
        tool_use_id="tc_gbrain_page",
        env=None,
    )
    assert PERSISTED_OUTPUT_TAG in out
    spilled = (get_spillover_dir() / "tc_gbrain_page.txt").read_text(encoding="utf-8")
    lines = spilled.splitlines()
    assert all(len(line) <= DEFAULT_MAX_LINE_LENGTH for line in lines)
    assert "# Long Knowledge Page" in spilled
    assert "Section 3499: detailed line content here." in spilled
    assert '"slug": "people/alex"' in spilled
    assert '"source": "store"' in spilled


def test_raw_oversized_single_line_json_spills_as_pageable_multiline_under_line_clamp():
    records = [
        {"index": i, "key": f"item_{i}", "value": f"Detailed record value {i} for pagination check."}
        for i in range(1_800)
    ]
    raw_json = json.dumps({"results": records}, ensure_ascii=False, separators=(",", ":"))
    assert "\n" not in raw_json
    assert len(raw_json) > 150_000

    out = maybe_persist_tool_result(
        content=raw_json,
        tool_name="knowledge_search",
        tool_use_id="tc_raw_json_150k",
        env=None,
    )
    assert PERSISTED_OUTPUT_TAG in out
    spilled = (get_spillover_dir() / "tc_raw_json_150k.txt").read_text(encoding="utf-8")
    lines = spilled.splitlines()
    assert len(lines) > 1_000
    assert all(len(line) <= DEFAULT_MAX_LINE_LENGTH for line in lines)
    assert json.loads(spilled) == {"results": records}


def test_overlong_single_line_string_inside_json_wraps_under_read_file_line_clamp():
    blob = "".join(f"token{i:05d} " for i in range(18_000))
    assert "\n" not in blob
    assert len(blob) > 150_000
    envelope = json.dumps({"result": json.dumps({"blob": blob})}, ensure_ascii=False)

    out = maybe_persist_tool_result(
        content=envelope,
        tool_name="mcp_blob_fetch",
        tool_use_id="tc_long_single_value",
        env=None,
    )
    assert PERSISTED_OUTPUT_TAG in out
    spilled = (get_spillover_dir() / "tc_long_single_value.txt").read_text(encoding="utf-8")
    lines = spilled.splitlines()
    assert len(lines) > 70
    assert all(len(line) <= DEFAULT_MAX_LINE_LENGTH for line in lines)
    # Every token from start to finish survived without truncation.
    rejoined = "".join(lines)
    assert "token00000 " in rejoined
    assert "token17999 " in rejoined


def test_default_inline_budgets_preserved_and_spill_failure_returns_incomplete_status(monkeypatch):
    cfg = BudgetConfig()
    assert cfg.default_result_size == DEFAULT_RESULT_SIZE_CHARS == 100_000
    assert cfg.turn_budget == DEFAULT_TURN_BUDGET_CHARS == 200_000

    import tools.results as trs

    monkeypatch.setattr(trs, "_write_to_spillover", lambda *_a, **_kw: None)
    payload = json.dumps({"result": json.dumps({"rows": list(range(25_000))})})
    out = maybe_persist_tool_result(
        content=payload,
        tool_name="mcp_brain_get_page",
        tool_use_id="tc_write_fail",
        env=None,
    )
    assert PERSISTED_OUTPUT_TAG not in out
    assert extract_persisted_path(out) is None
    assert "Truncated:" in out
    assert "could not be saved" in out


def test_single_line_json_with_lone_surrogate_spills_safely(tmp_path, monkeypatch):
    """P2-4: Single-line MCP JSON containing lone UTF-16 surrogates spills cleanly under ensure_ascii=False."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    raw_items = [f"item-{i}-\ud800-tail" for i in range(4_000)]
    envelope = json.dumps({"result": json.dumps({"items": raw_items}, ensure_ascii=True)})
    assert len(envelope) > DEFAULT_RESULT_SIZE_CHARS

    out = maybe_persist_tool_result(
        content=envelope,
        tool_name="mcp_surrogate_fetch",
        tool_use_id="tc_lone_surrogate",
        env=None,
    )
    assert PERSISTED_OUTPUT_TAG in out
    spilled_path = get_spillover_dir() / "tc_lone_surrogate.txt"
    text = spilled_path.read_text(encoding="utf-8")
    text.encode("utf-8")  # strictly valid UTF-8, zero lone surrogates
    assert "item-0-" in text
    assert "item-3999-" in text
