"""``channel_overrides.<chat>.reasoning_effort``: one chat's reasoning level.

Precedence is the model's: the session's own ``/reasoning``, then the chat's entry, then config.yaml
(per-model ``agent.reasoning_overrides``, then ``agent.reasoning_effort``). Real runner, real loaders.
"""

import json

import pytest

from gateway.config import ChannelOverride, Platform, load_gateway_config
from gateway.run import GatewayRunner
from gateway.session import SessionSource

MEDIUM = {"enabled": True, "effort": "medium"}
XHIGH = {"enabled": True, "effort": "xhigh"}
HIGH = {"enabled": True, "effort": "high"}


def _runner(tmp_path, monkeypatch, entry, agent=None):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr("gateway.run._hermes_home", home)
    (home / "config.yaml").write_text(json.dumps({
        "model": {"provider": "custom", "base_url": "http://127.0.0.1:9/v1", "default": "main/model"},
        "agent": agent or {"reasoning_effort": "xhigh"},
        "platforms": {"telegram": {"enabled": True, "channel_overrides": {"777": entry}}}}), encoding="utf-8")
    return GatewayRunner(load_gateway_config())


def _source(chat_id="777", **kw):
    return SessionSource(platform=Platform.TELEGRAM, chat_id=chat_id, chat_type="dm", user_id=chat_id, **kw)


def _level(runner, source):
    model, _runtime = runner._resolve_session_agent_runtime(source=source)
    return model, runner._resolve_session_reasoning_config(source=source, model=model)


def test_level_applies_to_its_chat_only_and_leaves_the_model_following_the_default(tmp_path, monkeypatch):
    runner = _runner(tmp_path, monkeypatch, {"reasoning_effort": "medium"})
    assert _level(runner, _source()) == ("main/model", MEDIUM)
    assert _level(runner, _source("888")) == ("main/model", XHIGH)
    assert runner._resolve_session_reasoning_config(model="main/model") == XHIGH  # no chat to look up


def test_level_beats_the_per_model_override(tmp_path, monkeypatch):
    runner = _runner(tmp_path, monkeypatch, {"reasoning_effort": "medium"},
                     agent={"reasoning_effort": "xhigh", "reasoning_overrides": {"main/model": "high"}})
    assert _level(runner, _source())[1] == MEDIUM
    assert _level(runner, _source("888"))[1] == HIGH


def test_session_reasoning_beats_the_level_until_it_is_cleared(tmp_path, monkeypatch):
    runner = _runner(tmp_path, monkeypatch, {"reasoning_effort": "medium"})
    source = _source()
    key = runner._session_key_for_source(source)
    runner._set_session_reasoning_override(key, HIGH)
    assert _level(runner, source)[1] == HIGH
    runner._set_session_reasoning_override(key, None)
    assert _level(runner, source)[1] == MEDIUM


@pytest.mark.parametrize("value, expected", [
    (False, {"enabled": False}), ("none", {"enabled": False}),
    ("hgih", XHIGH), (True, XHIGH), ("", XHIGH), (None, XHIGH),
])
def test_off_is_honored_and_an_unknown_level_falls_back(tmp_path, monkeypatch, value, expected):
    assert _level(_runner(tmp_path, monkeypatch, {"reasoning_effort": value}), _source())[1] == expected


def test_round_trip_keeps_an_explicit_off():
    assert ChannelOverride.from_dict({"reasoning_effort": False}).to_dict() == {"reasoning_effort": False}
    assert ChannelOverride.from_dict({"model": "m"}).to_dict() == {"model": "m"}
