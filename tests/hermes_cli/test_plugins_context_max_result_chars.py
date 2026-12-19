"""Contract tests for generic ``PluginContext.call_mcp(max_result_chars=...)``."""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast

import pytest

from hermes_cli.plugins_context import PluginContext


def _make_context(monkeypatch, payload_result: str, *, allowlist=("brain",)) -> PluginContext:
    manifest = SimpleNamespace(name="sample-plugin", key="sample-plugin", source="user", path=None)
    manager = SimpleNamespace(scope_key="test", owner_home=None)
    ctx = PluginContext(cast(Any, manifest), cast(Any, manager))
    monkeypatch.setattr(PluginContext, "_mcp_allowlist", staticmethod(lambda _pid: list(allowlist)))
    import tools.mcp.handlers as mcp_handlers

    monkeypatch.setattr(
        mcp_handlers,
        "_make_tool_handler",
        lambda *_a, **_kw: (lambda _args: json.dumps({"result": payload_result}, ensure_ascii=False)),
    )
    return ctx


def test_call_mcp_default_cap_remains_65536(monkeypatch):
    payload = "x" * 80_000
    ctx = _make_context(monkeypatch, payload)
    out = ctx.call_mcp("brain", "get_page", {"slug": "big"})
    assert out["ok"] is True
    assert out["truncated"] is True
    assert out["result"].startswith("x" * 65_536)
    assert out["result"].endswith("… [truncated]")


def test_call_mcp_explicit_max_result_chars_passes_80kb_and_350kb_untruncated(monkeypatch):
    for size in (80_000, 350_000):
        payload = "a" * size
        ctx = _make_context(monkeypatch, payload)
        out = ctx.call_mcp("brain", "get_page", {"slug": "large"}, max_result_chars=1_500_000)
        assert out["ok"] is True
        assert "truncated" not in out
        assert len(out["result"]) == size
        assert out["result"] == payload


def test_call_mcp_clamps_above_2_million_to_hard_cap(monkeypatch):
    payload = "z" * 2_050_000
    ctx = _make_context(monkeypatch, payload)
    out = ctx.call_mcp("brain", "get_page", {"slug": "huge"}, max_result_chars=5_000_000)
    assert out["ok"] is True
    assert out["truncated"] is True
    assert out["result"].startswith("z" * 2_000_000)
    assert len(out["result"]) == 2_000_000 + len("… [truncated]")


@pytest.mark.parametrize("bad_value", [0, -1, -100, True, False, 1.5, "1000"])
def test_call_mcp_invalid_max_result_chars_raises_value_error(monkeypatch, bad_value):
    called = []
    ctx = _make_context(monkeypatch, "ok")
    import tools.mcp.handlers as mcp_handlers

    monkeypatch.setattr(
        mcp_handlers,
        "_make_tool_handler",
        lambda *_a, **_kw: (lambda _args: called.append(1) or json.dumps({"result": "ok"})),
    )
    with pytest.raises(ValueError, match="max_result_chars"):
        ctx.call_mcp("brain", "get_page", max_result_chars=bad_value)
    assert called == []


def test_call_mcp_max_result_chars_is_keyword_only(monkeypatch):
    ctx = _make_context(monkeypatch, "ok")
    with pytest.raises(TypeError):
        cast(Any, ctx).call_mcp("brain", "get_page", {}, 30, False, 100_000)


def test_call_mcp_allowlist_checked_before_max_result_chars(monkeypatch):
    ctx = _make_context(monkeypatch, "ok", allowlist=())
    with pytest.raises(PermissionError):
        ctx.call_mcp("brain", "get_page", max_result_chars=-1)
