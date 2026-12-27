"""``compression.summary_input_max_chars``: how much old history one summary call reads."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.agent_init import _parse_compression_config
from agent.context_compressor import ContextCompressor
from agent.context_engine.host import build_stock_compressor

BUILT_IN = ContextCompressor._SUMMARY_INPUT_MAX_CHARS
# ~400K chars: over the built-in cap, under a raised one.
TURNS = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"record-{i:03d} " + "x" * 2000} for i in range(200)]


def _compressor(config):
    agent = SimpleNamespace(
        model="test/model", provider="", base_url="", api_mode="", api_key="", quiet_mode=True, session_id="s")
    settings = _parse_compression_config(agent, {"compression": config})
    return build_stock_compressor(
        agent, settings, None, 1_000_000, max_tokens=lambda _a: None, compressor_cls=ContextCompressor)


def _prompt(compressor):
    reply = MagicMock()
    reply.choices = [MagicMock()]
    reply.choices[0].message.content = "## Historical Task Snapshot\nDone."
    with patch("agent.context_compressor.call_llm", return_value=reply) as call:
        assert compressor._generate_summary(TURNS) is not None
    assert call.call_count == 1
    return "\n".join(m["content"] for m in call.call_args.kwargs["messages"] if m.get("content"))


def test_configured_cap_reads_the_history_the_built_in_cap_skips():
    default, raised = _prompt(_compressor({})), _prompt(_compressor({"summary_input_max_chars": 600_000}))
    assert "chars elided" in default and "chars elided" not in raised
    assert all(f"record-{i:03d} " in raised for i in range(200))
    assert not all(f"record-{i:03d} " in default for i in range(200))


def test_history_past_a_raised_cap_is_still_sampled_within_it():
    records = [f"record-{i:04d} " + "x" * 2000 for i in range(1000)]
    text, coverage = ContextCompressor._sample_summary_records(records, cap=600_000)
    assert BUILT_IN < len(text) <= 600_000
    assert "chars elided" in text and coverage["elided_record_count"] > 0
    assert text.startswith("record-0000 ") and records[-1] in text


@pytest.mark.parametrize("value", [None, 0, -5, "lots", float("inf"), 1000])
def test_unset_invalid_or_smaller_value_keeps_the_built_in_cap(value):
    assert _compressor({"summary_input_max_chars": value}).summary_input_max_chars == BUILT_IN
