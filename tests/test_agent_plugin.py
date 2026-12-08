import asyncio
from functools import partial
from unittest.mock import AsyncMock, Mock

import pytest
from nonebot.adapters.onebot.v11 import Message

from chatbot.agent.llm_client import LLMResponse
from chatbot.agent.service import AgentReply, AgentRequest, AgentService
from chatbot.agent.session import SessionKey
from chatbot.agent.tools import build_qq_registry
from chatbot.onebot import Adapter, ConfirmedMessageData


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
    assert request.session == plugin.SessionKey("qq", "1", "private", 42, 42)


@pytest.mark.asyncio
async def test_handler_send_failure_has_one_attempt(entertainment_plugin, monkeypatch):
    plugin = entertainment_plugin("agent")

    async def run(request, *, deliver):
        reply = AgentReply("final_reply", "[CQ:at,qq=42]")
        assert await deliver(reply) is False
        return reply

    service = Mock(run=AsyncMock(side_effect=run))
    monkeypatch.setattr(plugin, "_service", service)
    bot = Mock(self_id="1", send=AsyncMock(side_effect=RuntimeError("private adapter error")))
    event = Mock(user_id=42)
    await plugin.handle_agent(bot, event, Message("task"))
    service.run.assert_awaited_once()
    bot.send.assert_awaited_once_with(event, plugin.MessageSegment.text("[CQ:at,qq=42]"))


@pytest.mark.asyncio
@pytest.mark.parametrize("args", ["--reset", "  --reset \n"])
async def test_handler_routes_exact_reset_without_model(entertainment_plugin, monkeypatch, args):
    plugin = entertainment_plugin("agent")
    service = Mock(reset=Mock(return_value=AgentReply("reset", "已清空。")), run=AsyncMock())
    monkeypatch.setattr(plugin, "_service", service)
    bot = Mock(self_id="1", send=AsyncMock())
    event = Mock(user_id=42)

    await plugin.handle_agent(bot, event, Message(args))

    service.run.assert_not_awaited()
    service.reset.assert_called_once()
    request = service.reset.call_args.args[0]
    assert request.session == plugin.SessionKey("qq", "1", "private", 42, 42)
    bot.send.assert_awaited_once_with(event, plugin.MessageSegment.text("已清空。"))


@pytest.mark.asyncio
@pytest.mark.parametrize("task", ["--RESET", "--reset extra", "--resetting"])
async def test_handler_treats_reset_near_matches_as_tasks(entertainment_plugin, monkeypatch, task):
    plugin = entertainment_plugin("agent")

    async def run(request, *, deliver):
        reply = AgentReply("final_reply", "已处理。")
        assert await deliver(reply) == plugin.DeliveryReceipt(1)
        return reply

    service = Mock(run=AsyncMock(side_effect=run), reset=Mock())
    monkeypatch.setattr(plugin, "_service", service)
    bot = Mock(self_id="1", send=AsyncMock(return_value=ConfirmedMessageData(message_id=1)))
    event = Mock(user_id=42)

    await plugin.handle_agent(bot, event, Message(task))

    service.run.assert_awaited_once()
    service.reset.assert_not_called()
    assert service.run.await_args.args[0].task == task
    bot.send.assert_awaited_once_with(event, plugin.MessageSegment.text("已处理。"))


@pytest.mark.asyncio
async def test_delivery_timeout_releases_agent_slot_without_history(entertainment_plugin):
    plugin = entertainment_plugin("agent")
    adapter = Mock(spec=Adapter)
    adapter.config.api_timeout = 0.001
    adapter.send_agent_text = partial(Adapter.send_agent_text, adapter)
    sends = 0

    async def send(*args, **kwargs):
        nonlocal sends
        sends += 1
        if sends == 1:
            await asyncio.Future()
        return ConfirmedMessageData(message_id=1)

    bot = Mock(self_id="1", adapter=adapter, send=AsyncMock(side_effect=send))
    llm = AsyncMock(chat=AsyncMock(return_value=LLMResponse("已处理。", (), "stop", None)))
    service = AgentService(llm, build_qq_registry(), max_concurrent=1)
    session = SessionKey("qq", "1", "private", 42, 42)
    event = Mock(user_id=42)
    try:
        await plugin.run_agent_request(bot, event, service, AgentRequest(session, "first"))
        assert not service.is_chat_active(session)
        await plugin.run_agent_request(bot, event, service, AgentRequest(session, "second"))
        assert sends == 2
        messages = llm.chat.await_args.args[0]
        assert [message["role"] for message in messages] == ["system", "user"]
        assert messages[-1]["content"] == "second"
    finally:
        await service.aclose()
