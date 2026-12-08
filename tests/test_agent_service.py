import asyncio
import json
import logging
from unittest.mock import AsyncMock

import pytest

from chatbot.agent.budget import TurnBudget
from chatbot.agent.llm_client import LLMResponse, TokenUsage, ToolCall
from chatbot.agent.service import AgentRequest, AgentService, SessionKey
from chatbot.agent.tool_registry import ToolArguments, ToolRegistry
from chatbot.agent.tools import QQ_TOOLS, build_qq_registry


pytestmark = pytest.mark.asyncio
SESSION = SessionKey("bot-a", "private", 42)


def final(text="完成"):
    return LLMResponse(text, (), "stop", TokenUsage(10, 2, 12))


def call(name, arguments):
    return LLMResponse(None, (ToolCall("call-1", name, arguments),), "tool_calls", None)


def client(script):
    return AsyncMock(chat=AsyncMock(side_effect=script))


@pytest.mark.parametrize(("name", "arguments", "expected"), [
    ("add", '{"a":-12,"b":24}', {"sum": 12}),
    ("get_current_time", '{}', {"local_time": "2026-12-08 10:00:00"}),
    ("roll_dice", '{"count":2,"sides":6}', {"rolls": [2, 4], "total": 6}),
    ("flip_coin", '{}', {"side": "反面"}),
    ("random_choice", '{"options":[" 火锅 ","烧烤"]}', {"choice": "火锅"}),
])
async def test_qq_tools_return_actual_results(monkeypatch, name, arguments, expected):
    from chatbot.agent import tools
    monkeypatch.setattr(tools, "current_time", lambda: "2026-12-08 10:00:00")
    monkeypatch.setattr(tools, "roll_dice", lambda count, sides: [2, 4] if (count, sides) == (2, 6) else [])
    monkeypatch.setattr(tools, "flip_coin", lambda: "反面")
    monkeypatch.setattr(tools, "random_choice", lambda options: options[0])
    result = await build_qq_registry().execute(name, arguments, allowed_tools=QQ_TOOLS, timeout=1)
    assert result.ok
    assert result.value == expected
    assert len(result.to_json()) <= 1024


@pytest.mark.parametrize(("name", "arguments"), [
    ("add", '{"a":true,"b":1}'),
    ("add", '{"a":1000000000001,"b":1}'),
    ("add", '{"a":"1","b":1}'),
    ("roll_dice", '{"count":11}'),
    ("roll_dice", '{"sides":1}'),
    ("roll_dice", '{"sides":101}'),
    ("random_choice", '{"options":["a"," a "]}'),
    ("random_choice", '{"options":["","b"]}'),
    ("random_choice", json.dumps({"options": ["a" * 51, "b"]})),
    ("random_choice", json.dumps({"options": list(map(str, range(21)))})),
    ("flip_coin", '{"count":2}'),
    ("get_current_time", ' ' * 4097 + '{}'),
])
async def test_qq_tools_validate_arguments(name, arguments):
    result = await build_qq_registry().execute(name, arguments, allowed_tools=QQ_TOOLS, timeout=1)
    assert result.code == "invalid_arguments"


async def test_registry_bounds_serialized_output():
    async def oversized(_arguments):
        return "x" * 1024

    registry = ToolRegistry(max_result_chars=1024)
    registry.register("add", "Test bounded output", ToolArguments, oversized)
    result = await registry.execute("add", "{}", allowed_tools=QQ_TOOLS, timeout=1)
    assert result.code == "tool_error"


async def test_tool_failure_is_reported_from_receipt_even_if_model_claims_success(caplog):
    async def fail(_arguments):
        raise RuntimeError("private provider error")

    registry = ToolRegistry()
    registry.register("add", "Test failed execution", ToolArguments, fail)
    llm = client([call("add", "{}"), final("工具成功了")])
    service = AgentService(llm, registry)
    request = AgentRequest(SESSION, "private prompt")
    with caplog.at_level(logging.INFO, logger="chatbot.agent"):
        reply = await service.run(request)
    assert reply.reason == "tool_failed"
    assert "工具调用失败" in reply.text
    history = llm.chat.await_args.args[0]
    assert json.loads(history[-1]["content"])["error"]["code"] == "tool_error"
    assert f"turn_id={request.turn_id} attempt=1 tool=add status=tool_error" in caplog.text
    assert all(x not in caplog.text for x in ("private provider error", "private prompt", "工具成功了"))
    await service.aclose()


@pytest.mark.parametrize(("script", "budget", "reason", "phrase"), [
    ([RuntimeError("private provider error")], TurnBudget(), "model_error", "模型调用失败"),
    ([TimeoutError()], TurnBudget(), "model_timeout", "超时"),
    ([call("add", '{"a":1,"b":2}')], TurnBudget(max_model_calls=1), "model_budget", "调用上限"),
    ([call("add", '{"a":1,"b":2}')], TurnBudget(max_tool_calls=0), "tool_budget", "调用上限"),
])
async def test_terminal_status(script, budget, reason, phrase):
    service = AgentService(client(script), build_qq_registry(), budget=budget)
    reply = await service.run(AgentRequest(SESSION, "test"))
    assert reply.reason == reason
    assert phrase in reply.text
    assert "private provider error" not in reply.text
    await service.aclose()


async def test_global_limit_session_namespaces_and_history_isolation():
    reached = asyncio.Queue()
    resume = asyncio.Event()

    async def chat(messages, tools):
        assert len(messages) == 2
        assert {tool["function"]["name"] for tool in tools} == QQ_TOOLS
        task = messages[1]["content"]
        reached.put_nowait(task)
        await resume.wait()
        return final(task)

    llm = client(chat)
    service = AgentService(llm, build_qq_registry())
    sessions = [SESSION, SessionKey("bot-a", "group", 42), SessionKey("bot-b", "private", 42)]
    async with asyncio.TaskGroup() as turns:
        tasks = []
        for index, session in enumerate(sessions):
            tasks.append(turns.create_task(service.run(AgentRequest(session, str(index)))))
            assert await asyncio.wait_for(reached.get(), 1) == str(index)
            if index == 0:
                assert (await service.run(AgentRequest(SESSION, "busy session"))).reason == "busy"
        assert (await service.run(AgentRequest(SessionKey("bot-b", "group", 42), "busy global"))).reason == "busy"
        assert llm.chat.await_count == 3
        resume.set()
    assert [task.result().text for task in tasks] == ["0", "1", "2"]
    assert (await service.run(AgentRequest(SESSION, "fresh"))).text == "fresh"
    await service.aclose()


@pytest.mark.parametrize("end", ["cancel", "timeout", "shutdown"])
async def test_inflight_request_releases_resources(end, caplog):
    started = asyncio.Event()
    interrupted = asyncio.Event()

    async def chat(messages, _tools):
        if messages[1]["content"] == "fresh":
            return final()
        started.set()
        try:
            await asyncio.Future()
        finally:
            interrupted.set()

    llm = client(chat)
    budget = TurnBudget(total_timeout=0.1) if end == "timeout" else TurnBudget()
    service = AgentService(llm, build_qq_registry(), budget=budget)
    request = AgentRequest(SESSION, "hold")
    with caplog.at_level(logging.INFO, logger="chatbot.agent"):
        task = asyncio.create_task(service.run(request))
        await asyncio.wait_for(started.wait(), 1)
        if end == "shutdown":
            await service.aclose()
        elif end == "cancel":
            task.cancel()

        if end == "timeout":
            assert (await asyncio.wait_for(task, 1)).reason == "total_timeout"
        else:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            assert f"turn_id={request.turn_id} chat_type=private reason=cancelled" in caplog.text

    assert interrupted.is_set()
    reply = await service.run(AgentRequest(SESSION, "fresh"))
    assert reply.reason == ("closing" if end == "shutdown" else "final_reply")
    await service.aclose()
    await service.aclose()
    llm.aclose.assert_awaited_once()
