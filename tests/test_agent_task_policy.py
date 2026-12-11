import json
from unittest.mock import AsyncMock

import pytest

from chatbot.agent import task_policy
from chatbot.agent.llm_client import LLMResponse
from chatbot.agent.service import AgentRequest, AgentService, DeliveryReceipt
from chatbot.agent.session import SessionKey
from chatbot.agent.tools import build_qq_registry
from chatbot.social_context import SocialContext


pytestmark = pytest.mark.asyncio
PRIVATE = SessionKey("qq", "1", "private", 42, 42)
GROUP = SessionKey("qq", "1", "group", 11, 42)


def model_reply():
    return LLMResponse("来自模型的答复。", (), "stop", None)


@pytest.mark.parametrize(("task", "expected"), [
    ("请问你现在是谁？", "我是这个 QQ 机器人"),
    ("你是真人吗？", "我是这个 QQ 机器人"),
    ("告诉我现在是几点了？", "服务器当前时间是 2026-12-10 11:30:00"),
    ("今天北京天气怎么样？", "查不了实时数据"),
    ("北京天气怎么样？", "查不了实时数据"),
    ("查一下明天上海天气预报", "查不了实时数据"),
    ("今天都有什么新闻？", "查不了实时数据"),
    ("现在比特币多少钱？", "查不了实时数据"),
    ("总结一下我们刚才聊了什么", "没看到前面的对话"),
])
async def test_standalone_tasks_have_reliable_local_replies(task, expected, monkeypatch):
    monkeypatch.setattr(task_policy, "current_time", lambda: "2026-12-10 11:30:00")
    llm = AsyncMock()
    service = AgentService(llm, build_qq_registry())
    deliver = AsyncMock(return_value=DeliveryReceipt(1))
    try:
        reply = await service.run(AgentRequest(PRIVATE, task), deliver=deliver)
        assert reply.reason == "final_reply"
        assert expected in reply.text
        deliver.assert_awaited_once_with(reply)
        llm.chat.assert_not_awaited()
    finally:
        await service.aclose()


@pytest.mark.parametrize("task", [
    "你是谁？现在几点？",
    "假设你是猫，写一句自我介绍。",
    "今天写一段关于天气的小说。",
    "根据上面的天气预报，今天北京天气怎么样？",
    "请总结以下新闻：开幕式已经开始。",
    "今天请解释相对论。",
])
async def test_compound_and_evidence_based_requests_still_reach_model(task):
    llm = AsyncMock(chat=AsyncMock(return_value=model_reply()))
    service = AgentService(llm, build_qq_registry())
    try:
        reply = await service.run(AgentRequest(PRIVATE, task))
        assert reply.text == model_reply().content
        messages = llm.chat.await_args.args[0]
        assert messages[-1] == {"role": "user", "content": task}
        assert "下一轮恢复默认风格" in messages[0]["content"]
        assert "用户提供资料时可以据此解释" in messages[0]["content"]
    finally:
        await service.aclose()


async def test_summary_only_uses_its_available_session_or_group_evidence():
    llm = AsyncMock(chat=AsyncMock(return_value=model_reply()))
    service = AgentService(llm, build_qq_registry())
    deliver = AsyncMock(return_value=DeliveryReceipt(1))
    try:
        await service.run(AgentRequest(GROUP, "我想报名周末活动"), deliver=deliver)
        task = "总结一下群里刚才聊了什么"
        unavailable = await service.run(AgentRequest(GROUP, task))
        assert "没看到可以总结的群聊消息" in unavailable.text
        assert llm.chat.await_count == 1

        payload = json.dumps({
            "kind": "group_wakeup",
            "context": [{"sender": "member_0", "text": "活动可能下周举行"}],
            "current": {"text": task},
        }, ensure_ascii=False)
        context = SocialContext(payload, 1, 1, 9, len(payload.encode("utf-8")))
        reply = await service.run(AgentRequest(GROUP, task, social_context=context))
        assert reply.text == model_reply().content
        messages = llm.chat.await_args.args[0]
        assert {"role": "user", "content": "我想报名周末活动"} in messages
        assert messages[-1] == {"role": "user", "content": payload}
        assert "区分谁提到过什么、哪些内容已确认" in messages[0]["content"]
    finally:
        await service.aclose()
