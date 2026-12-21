"""Slack adapter routing onto the slack-sdk Agent Sessions API (agents.sessions.*)."""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig
from tests.gateway.test_slack import SlackAdapter, _slack_mod


@pytest.fixture(autouse=True)
def _pin_legacy_assistant_threads_api():
    """Pin the SDK capability probe to the legacy assistant.threads API and
    restore it afterwards, so tests that flip the cached flag on don't leak."""
    prev = _slack_mod._AGENT_SESSIONS_SUPPORTED
    _slack_mod._AGENT_SESSIONS_SUPPORTED = False
    _slack_mod._STATUS_FAILURES_REPORTED.clear()
    yield
    _slack_mod._AGENT_SESSIONS_SUPPORTED = prev
    _slack_mod._STATUS_FAILURES_REPORTED.clear()


class TestAgentSessionsApiRouting:
    """slack-sdk 3.44.0 Agent Sessions API (assistant_view deprecation Feb 2027).

    When the installed slack-sdk ships agents.sessions.* typed methods, status
    and title calls route through them; older SDKs keep using the legacy
    assistant.threads.* methods (compat bridge on Slack's side).
    """

    def _adapter(self):
        config = PlatformConfig(enabled=True, token="xoxb-fake-token")
        a = SlackAdapter(config)
        a._app = MagicMock()
        a._app.client = AsyncMock()
        return a

    @pytest.mark.asyncio
    async def test_typing_uses_agent_sessions_when_supported(self):
        _slack_mod._AGENT_SESSIONS_SUPPORTED = True
        a = self._adapter()
        a._app.client.agents_sessions_setStatus = AsyncMock()
        a._app.client.assistant_threads_setStatus = AsyncMock()
        await a.send_typing("C123", metadata={"thread_id": "parent_ts"})
        a._app.client.agents_sessions_setStatus.assert_called_once_with(
            channel_id="C123",
            thread_ts="parent_ts",
            status="processing",
        )
        a._app.client.assistant_threads_setStatus.assert_not_called()

    @pytest.mark.asyncio
    async def test_stop_typing_clears_via_agent_sessions(self):
        _slack_mod._AGENT_SESSIONS_SUPPORTED = True
        a = self._adapter()
        a._app.client.agents_sessions_setStatus = AsyncMock()
        a._app.client.assistant_threads_setStatus = AsyncMock()
        await a.send_typing("C123", metadata={"thread_id": "parent_ts"})
        a._app.client.agents_sessions_setStatus.reset_mock()
        await a.stop_typing("C123", metadata={"thread_id": "parent_ts"})
        a._app.client.agents_sessions_setStatus.assert_called_once_with(
            channel_id="C123",
            thread_ts="parent_ts",
            status="active",
        )
        a._app.client.assistant_threads_setStatus.assert_not_called()

    @pytest.mark.asyncio
    async def test_thread_title_uses_agents_sessions_rename(self):
        _slack_mod._AGENT_SESSIONS_SUPPORTED = True
        a = self._adapter()
        a.config.extra["assistant_thread_titles"] = True
        a._app.client.agents_sessions_rename = AsyncMock()
        a._app.client.assistant_threads_setTitle = AsyncMock()
        await a._set_assistant_thread_title("D123", "171234.0001", "Summarize the incident")
        a._app.client.agents_sessions_rename.assert_called_once_with(
            channel_id="D123",
            thread_ts="171234.0001",
            title="Summarize the incident",
        )
        a._app.client.assistant_threads_setTitle.assert_not_called()

    @pytest.mark.asyncio
    async def test_every_working_phrase_and_refresh_sends_processing(self):
        """Live status phrases and refreshes are display text; Agent Sessions only takes enums."""
        _slack_mod._AGENT_SESSIONS_SUPPORTED = True
        a = self._adapter()
        a._app.client.agents_sessions_setStatus = AsyncMock()
        a._app.client.assistant_threads_setStatus = AsyncMock()
        meta = {"thread_id": "parent_ts"}
        await a.send_typing("C123", metadata=meta)
        a.set_status_text("C123", "is running tests…")
        await a.send_typing("C123", metadata=meta)
        await a.stop_typing("C123", metadata=meta)
        assert [c.kwargs for c in a._app.client.agents_sessions_setStatus.await_args_list] == [
            {"channel_id": "C123", "thread_ts": "parent_ts", "status": "processing"},
            {"channel_id": "C123", "thread_ts": "parent_ts", "status": "processing"},
            {"channel_id": "C123", "thread_ts": "parent_ts", "status": "active"},
        ]
        a._app.client.assistant_threads_setStatus.assert_not_called()

    @pytest.mark.asyncio
    async def test_rejected_agent_sessions_call_falls_back_to_legacy_text(self, caplog):
        """A rejected Agent Sessions call (invalid_arguments, not_allowed, ...) degrades to the
        legacy endpoint with the original text, and is reported visibly exactly once."""
        _slack_mod._AGENT_SESSIONS_SUPPORTED = True
        a = self._adapter()
        rejected = Exception("The request to the Slack API failed.")
        rejected.response = {"ok": False, "error": "not_allowed"}
        a._app.client.agents_sessions_setStatus = AsyncMock(side_effect=rejected)
        a._app.client.assistant_threads_setStatus = AsyncMock()
        a.set_status_text("C123", "is running tests…")
        meta = {"thread_id": "parent_ts"}
        with caplog.at_level(logging.DEBUG, logger=_slack_mod.logger.name):
            await a.send_typing("C123", metadata=meta)
            await a.send_typing("C123", metadata=meta)
            await a.stop_typing("C123", metadata=meta)
        assert [c.kwargs["status"] for c in a._app.client.agents_sessions_setStatus.await_args_list] == [
            "processing", "processing", "active"]
        assert [c.kwargs for c in a._app.client.assistant_threads_setStatus.await_args_list] == [
            {"channel_id": "C123", "thread_ts": "parent_ts", "status": "is running tests…"},
            {"channel_id": "C123", "thread_ts": "parent_ts", "status": "is running tests…"},
            {"channel_id": "C123", "thread_ts": "parent_ts", "status": ""},
        ]
        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(warnings) == 1
        assert "agents.sessions.setStatus" in warnings[0].getMessage()
        assert "not_allowed" in warnings[0].getMessage()

    @pytest.mark.asyncio
    async def test_both_endpoints_failing_never_raises_and_warns_once_per_endpoint(self, caplog):
        _slack_mod._AGENT_SESSIONS_SUPPORTED = True
        a = self._adapter()
        a._app.client.agents_sessions_setStatus = AsyncMock(side_effect=RuntimeError("down"))
        a._app.client.assistant_threads_setStatus = AsyncMock(side_effect=RuntimeError("down"))
        with caplog.at_level(logging.DEBUG, logger=_slack_mod.logger.name):
            for _ in range(3):
                await a.send_typing("C123", metadata={"thread_id": "parent_ts"})
        warned = sorted(r.getMessage().split()[1] for r in caplog.records if r.levelno >= logging.WARNING)
        assert warned == ["agents.sessions.setStatus", "assistant.threads.setStatus"]

    @pytest.mark.asyncio
    async def test_legacy_sdk_keeps_free_text_and_empty_clear(self):
        a = self._adapter()  # autouse fixture pins the legacy assistant.threads API
        a._app.client.assistant_threads_setStatus = AsyncMock()
        a.set_status_text("C123", "is running tests…")
        await a.send_typing("C123", metadata={"thread_id": "parent_ts"})
        await a.stop_typing("C123", metadata={"thread_id": "parent_ts"})
        assert [c.kwargs["status"] for c in a._app.client.assistant_threads_setStatus.await_args_list] == [
            "is running tests…", ""]
