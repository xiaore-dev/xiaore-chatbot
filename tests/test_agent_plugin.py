import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from nonebot.adapters.onebot.v11 import Message

from chatbot.agent.service import AgentReply


@pytest.mark.asyncio
async def test_handler_cancellation_never_sends(entertainment_plugin, monkeypatch):
    plugin = entertainment_plugin("agent")
    service = Mock(run=AsyncMock(side_effect=asyncio.CancelledError))
    monkeypatch.setattr(plugin, "_service", service)
    bot = Mock(self_id="1", send=AsyncMock())
    event = Mock(user_id=42)
    with pytest.raises(asyncio.CancelledError):
        await plugin.handle_agent(bot, event, Message(" task "))
    bot.send.assert_not_awaited()
    request = service.run.await_args.args[0]
    assert request.task == "task"
    assert request.session == plugin.SessionKey("1", "private", 42)


@pytest.mark.asyncio
async def test_handler_send_failure_has_one_attempt(entertainment_plugin, monkeypatch):
    plugin = entertainment_plugin("agent")
    service = Mock(run=AsyncMock(return_value=AgentReply("final_reply", "[CQ:at,qq=42]")))
    monkeypatch.setattr(plugin, "_service", service)
    bot = Mock(self_id="1", send=AsyncMock(side_effect=RuntimeError("private adapter error")))
    event = Mock(user_id=42)
    await plugin.handle_agent(bot, event, Message("task"))
    service.run.assert_awaited_once()
    bot.send.assert_awaited_once_with(event, plugin.MessageSegment.text("[CQ:at,qq=42]"))
