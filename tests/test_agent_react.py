import asyncio
import json
import logging
from copy import deepcopy

import httpx2 as httpx
import pytest
from openai import AsyncOpenAI

from chatbot.agent.budget import TurnBudget
from chatbot.agent.config import AgentConfig
from chatbot.agent.errors import LLMResponseError, LLMTimeoutError
from chatbot.agent.llm_client import LLMResponse, OpenAICompatibleClient, ToolCall
from chatbot.agent.react import ReActEngine, RunStatus, TerminationReason
from chatbot.agent.tool_registry import ToolArguments, ToolRegistry
from chatbot.agent.tools import register_add_tool


pytestmark = pytest.mark.asyncio
USER_MESSAGES = [{"role": "user", "content": "请帮我计算"}]


class ScriptedLLM:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []

    async def chat(self, messages, tools=None):
        self.requests.append((deepcopy(messages), deepcopy(tools)))
        try:
            response = next(self.responses)
        except StopIteration:
            pytest.fail("模型被调用次数超出预期")
        if isinstance(response, Exception):
            raise response
        if callable(response):
            return await response()
        return response

    async def aclose(self):
        pass


class EmptyArguments(ToolArguments):
    pass


@pytest.fixture
def registry():
    registry = ToolRegistry()
    register_add_tool(registry)
    return registry


def reply(content="计算完成", *, finish_reason="stop"):
    return LLMResponse(content, (), finish_reason, None)


def tools_requested(*calls):
    return LLMResponse(None, calls, "tool_calls", None)


def add_call(call_id, a=2, b=3):
    return ToolCall(call_id, "add", json.dumps({"a": a, "b": b}))


def assert_tool_message(message, call_id, payload):
    assert set(message) == {"role", "tool_call_id", "content"}
    assert message["role"] == "tool"
    assert message["tool_call_id"] == call_id
    assert json.loads(message["content"]) == payload


async def test_text_reply_completes_without_tools(registry):
    llm = ScriptedLLM(reply("你好"))

    result = await ReActEngine(llm, registry).run(USER_MESSAGES)

    assert (result.status, result.reason, result.reply) == (
        RunStatus.COMPLETED, TerminationReason.FINAL_REPLY, "你好",
    )
    assert (result.model_calls, result.tool_calls) == (1, 0)
    assert result.elapsed_seconds >= 0
    assert llm.requests[0][0] == USER_MESSAGES
    assert not llm.requests[0][1]


async def test_single_tool_preserves_assistant_and_tool_call_id(registry, caplog):
    call = ToolCall("call_one", "add", ' { "a": 2, "b": 3 }\n')
    llm = ScriptedLLM(tools_requested(call), reply("结果是 5"))
    messages = deepcopy(USER_MESSAGES)

    with caplog.at_level(logging.INFO, logger="chatbot.agent"):
        result = await ReActEngine(llm, registry).run(messages, allowed_tools={"add"})

    assert (result.status, result.reply, result.model_calls, result.tool_calls) == (
        RunStatus.COMPLETED, "结果是 5", 2, 1,
    )
    assert messages == USER_MESSAGES
    first_messages, first_tools = llm.requests[0]
    assert first_messages == USER_MESSAGES
    assert [tool["function"]["name"] for tool in first_tools] == ["add"]
    next_messages, next_tools = llm.requests[1]
    assert next_tools == first_tools
    assert next_messages[:-1] == [
        *USER_MESSAGES,
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": call.id, "type": "function",
                "function": {"name": "add", "arguments": call.arguments},
            }],
        },
    ]
    assert_tool_message(next_messages[-1], call.id, {"ok": True, "result": {"sum": 5}})
    assert any("tool=add status=ok" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(
    ("model", "base_url", "reasoning"),
    [
        ("fake-compatible-model", "https://model.example.invalid/v1", {}),
        (
            "MiniMax-M3.1-Flash",
            "https://api.minimax.cn/v1",
            {"reasoning_content": "Use the add tool for 7 + 4.\n"},
        ),
    ],
    ids=["generic", "minimax"],
)
async def test_react_loop_round_trips_through_the_openai_sdk_without_network(
    registry, model, base_url, reasoning,
):
    requests = []
    model_message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "sdk_call",
            "type": "function",
            "function": {"name": "add", "arguments": '{"a":7,"b":4}'},
        }],
        **reasoning,
    }
    final_message = {"role": "assistant", "content": "11", **reasoning}

    async def handler(request):
        assert str(request.url) == f"{base_url}/chat/completions"
        requests.append(json.loads(request.content))
        first_request = len(requests) == 1
        return httpx.Response(200, json={
            "id": "chatcmpl-offline",
            "object": "chat.completion",
            "created": 1700000000,
            "model": model,
            "choices": [{
                "index": 0,
                "finish_reason": "tool_calls" if first_request else "stop",
                "message": model_message if first_request else final_message,
            }],
        })

    config = AgentConfig(
        enabled=True, api_key="test-only",
        base_url=base_url, model=model,
        timeout=2,
    )
    async with AsyncOpenAI(
        api_key=config.api_key,
        base_url="https://original.invalid/v1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    ) as sdk:
        client = OpenAICompatibleClient(config, sdk_client=sdk)
        try:
            result = await ReActEngine(client, registry).run(USER_MESSAGES, allowed_tools={"add"})
        finally:
            await client.aclose()

    assert (result.status, result.reply, result.model_calls, result.tool_calls) == (
        RunStatus.COMPLETED, "11", 2, 1,
    )
    first, second = requests
    assert first["model"] == second["model"] == config.model
    assert first["tools"] == second["tools"] == registry.schemas({"add"})
    assert first["messages"] == USER_MESSAGES
    assert second["messages"][:-1] == [*USER_MESSAGES, model_message]
    assert_tool_message(second["messages"][-1], "sdk_call", {"ok": True, "result": {"sum": 11}})


async def test_multiple_rounds_preserve_entire_tool_history(registry):
    llm = ScriptedLLM(
        tools_requested(add_call("first")),
        tools_requested(add_call("second", 5, 4)),
        reply("结果是 9"),
    )

    result = await ReActEngine(llm, registry).run(USER_MESSAGES, allowed_tools={"add"})

    assert (result.status, result.reply, result.model_calls, result.tool_calls) == (
        RunStatus.COMPLETED, "结果是 9", 3, 2,
    )
    history = llm.requests[2][0]
    assert [message["role"] for message in history] == [
        "user", "assistant", "tool", "assistant", "tool",
    ]
    assert history[:3] == llm.requests[1][0]
    assert_tool_message(history[2], "first", {"ok": True, "result": {"sum": 5}})
    assert_tool_message(history[4], "second", {"ok": True, "result": {"sum": 9}})


async def test_multiple_tools_in_one_response_execute_sequentially(registry):
    execution_order = []

    async def record(arguments):
        execution_order.append("start")
        await asyncio.sleep(0)
        execution_order.append("finish")
        return len(execution_order)

    registry.register("record", "Record a test observation.", EmptyArguments, record)
    calls = (ToolCall("first", "record", "{}"), ToolCall("second", "record", "{}"))
    llm = ScriptedLLM(tools_requested(*calls), reply())

    result = await ReActEngine(llm, registry).run(USER_MESSAGES, allowed_tools={"record"})

    assert (result.status, result.model_calls, result.tool_calls) == (RunStatus.COMPLETED, 2, 2)
    assert execution_order == ["start", "finish", "start", "finish"]
    history = llm.requests[1][0]
    assert [call["id"] for call in history[-3]["tool_calls"]] == ["first", "second"]
    assert_tool_message(history[-2], "first", {"ok": True, "result": 2})
    assert_tool_message(history[-1], "second", {"ok": True, "result": 4})


@pytest.mark.parametrize("name,arguments,allowed_tools,code", [
    ("missing", "{}", {"add"}, "unknown_tool"),
    ("add", '{"a":2,"b":3}', set(), "unauthorized_tool"),
    ("add", '{"a":', {"add"}, "invalid_json"),
    ("add", '{"a":"2","b":3}', {"add"}, "invalid_arguments"),
])
async def test_rejected_tool_attempt_produces_a_failure_message(
    registry, name, arguments, allowed_tools, code,
):
    llm = ScriptedLLM(tools_requested(ToolCall("rejected", name, arguments)), reply("无法执行"))

    result = await ReActEngine(llm, registry).run(USER_MESSAGES, allowed_tools=allowed_tools)

    assert (result.status, result.reply, result.model_calls, result.tool_calls) == (
        RunStatus.COMPLETED, "无法执行", 2, 1,
    )
    observation = llm.requests[1][0][-1]
    assert observation["role"] == "tool"
    assert observation["tool_call_id"] == "rejected"
    payload = json.loads(observation["content"])
    assert payload["ok"] is False
    assert payload["error"]["code"] == code
    assert "result" not in payload


async def test_tool_exception_is_safe_and_observed(registry, caplog):
    secret = "private_tool_error_detail"
    private_prompt = "private_chat_content"
    private_call_id = "private_provider_call_id"

    async def broken(arguments):
        raise RuntimeError(secret)

    registry.register("broken", "Raise an error.", EmptyArguments, broken)
    llm = ScriptedLLM(tools_requested(ToolCall(private_call_id, "broken", "{}")), reply())
    messages = [{"role": "user", "content": private_prompt}]

    with caplog.at_level(logging.INFO, logger="chatbot.agent"):
        result = await ReActEngine(llm, registry).run(messages, allowed_tools={"broken"})

    assert (result.status, result.tool_calls) == (RunStatus.COMPLETED, 1)
    observation = llm.requests[1][0][-1]
    assert json.loads(observation["content"])["error"]["code"] == "tool_error"
    assert secret not in observation["content"]
    records = [record for record in caplog.records if record.name.startswith("chatbot.agent")]
    assert records
    metadata = repr([record.__dict__ for record in records])
    assert "tool_error" in metadata
    assert "completed" in metadata
    assert all(private not in metadata for private in (secret, private_prompt, private_call_id))


@pytest.mark.parametrize("swallow_timeout", [False, True], ids=["propagated", "swallowed"])
async def test_per_tool_timeout_recovers_with_model_reply(registry, swallow_timeout):
    stopped = asyncio.Event()

    async def waiting_tool(arguments):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if not swallow_timeout:
                raise
            return {"late": True}
        finally:
            stopped.set()

    registry.register("waiting", "Wait for cancellation.", EmptyArguments, waiting_tool)
    llm = ScriptedLLM(tools_requested(ToolCall("slow", "waiting", "{}")), reply("工具超时"))
    result = await ReActEngine(llm, registry).run(
        USER_MESSAGES, allowed_tools={"waiting"}, budget=TurnBudget(tool_timeout=0.05),
    )

    assert stopped.is_set()
    assert (result.status, result.reply, result.model_calls, result.tool_calls) == (
        RunStatus.COMPLETED, "工具超时", 2, 1,
    )
    payload = json.loads(llm.requests[1][0][-1]["content"])
    assert payload["ok"] is False
    assert payload["error"]["code"] == "tool_timeout"


@pytest.mark.parametrize("error,status,reason", [
    (RuntimeError("private_model_error"), RunStatus.FAILED, TerminationReason.MODEL_ERROR),
    (LLMTimeoutError("model timed out"), RunStatus.TIMED_OUT, TerminationReason.MODEL_TIMEOUT),
    (LLMResponseError("bad response"), RunStatus.FAILED, TerminationReason.INVALID_RESPONSE),
])
async def test_model_failure_returns_a_structured_result(registry, error, status, reason):
    llm = ScriptedLLM(error)

    result = await ReActEngine(llm, registry).run(USER_MESSAGES)

    assert (result.status, result.reason, result.reply) == (status, reason, None)
    assert (result.model_calls, result.tool_calls) == (1, 0)


async def test_model_call_budget_caps_model_requests(registry):
    llm = ScriptedLLM(tools_requested(add_call("last")))

    result = await ReActEngine(llm, registry).run(
        USER_MESSAGES, allowed_tools={"add"}, budget=TurnBudget(max_model_calls=1),
    )

    assert (result.status, result.reason, result.reply) == (
        RunStatus.BUDGET_EXHAUSTED, TerminationReason.MODEL_BUDGET, None,
    )
    assert (result.model_calls, result.tool_calls, len(llm.requests)) == (1, 1, 1)


async def test_tool_budget_counts_failures_and_bounds_a_batch(registry):
    executed = []

    async def tracked(arguments):
        executed.append("tracked")
        return True

    registry.register("tracked", "Record execution.", EmptyArguments, tracked)
    llm = ScriptedLLM(tools_requested(
        ToolCall("failed", "missing", "{}"),
        ToolCall("over_budget", "tracked", "{}"),
    ))

    result = await ReActEngine(llm, registry).run(
        USER_MESSAGES, allowed_tools={"tracked"}, budget=TurnBudget(max_tool_calls=1),
    )

    assert (result.status, result.reason, result.reply) == (
        RunStatus.BUDGET_EXHAUSTED, TerminationReason.TOOL_BUDGET, None,
    )
    assert (result.model_calls, result.tool_calls, len(llm.requests)) == (1, 1, 1)
    assert executed == []


async def test_final_reply_is_allowed_after_last_tool_attempt(registry):
    llm = ScriptedLLM(tools_requested(add_call("last")), reply())

    result = await ReActEngine(llm, registry).run(
        USER_MESSAGES, allowed_tools={"add"},
        budget=TurnBudget(max_model_calls=2, max_tool_calls=1),
    )

    assert (result.status, result.reason) == (RunStatus.COMPLETED, TerminationReason.FINAL_REPLY)
    assert (result.model_calls, result.tool_calls) == (2, 1)


@pytest.mark.parametrize("stage", ["model", "tool"])
@pytest.mark.parametrize("swallow_timeout", [False, True], ids=["propagated", "swallowed"])
async def test_total_timeout_interrupts_pending_work(registry, stage, swallow_timeout):
    stopped = asyncio.Event()

    async def waiting():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if not swallow_timeout:
                raise
            return reply("超时后的回复")
        finally:
            stopped.set()

    async def waiting_tool(arguments):
        await waiting()

    registry.register("waiting", "Wait for cancellation.", EmptyArguments, waiting_tool)
    model_step = waiting if stage == "model" else tools_requested(ToolCall("slow", "waiting", "{}"))
    llm = ScriptedLLM(model_step)

    result = await asyncio.wait_for(
        ReActEngine(llm, registry).run(
            USER_MESSAGES, allowed_tools={"waiting"},
            budget=TurnBudget(total_timeout=0.1, tool_timeout=30),
        ),
        timeout=2,
    )

    assert stopped.is_set()
    assert (result.status, result.reason, result.reply) == (
        RunStatus.TIMED_OUT, TerminationReason.TOTAL_TIMEOUT, None,
    )
    assert (result.model_calls, result.tool_calls) == (1, int(stage == "tool"))


@pytest.mark.parametrize("stage", ["model", "tool"])
async def test_cancellation_propagates_to_the_caller_and_pending_work(registry, stage):
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def waiting():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def waiting_tool(arguments):
        await waiting()

    registry.register("waiting", "Wait for cancellation.", EmptyArguments, waiting_tool)
    model_step = waiting if stage == "model" else tools_requested(ToolCall("slow", "waiting", "{}"))
    task = asyncio.create_task(ReActEngine(ScriptedLLM(model_step), registry).run(
        USER_MESSAGES, allowed_tools={"waiting"},
    ))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
    finally:
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)
    assert stopped.is_set()


@pytest.mark.parametrize("response", [
    reply(None),
    reply(" \n\t "),
    reply("不完整回复", finish_reason="length"),
    reply("经过过滤", finish_reason="content_filter"),
    reply("missing calls", finish_reason="tool_calls"),
    tools_requested(add_call("duplicate"), add_call("duplicate")),
    tools_requested(ToolCall("", "add", '{"a":2,"b":3}')),
    {"content": "wrong response type"},
], ids=[
    "none", "blank", "truncated", "filtered", "missing-tool-calls",
    "duplicate-ids", "missing-id", "wrong-type",
])
async def test_empty_or_invalid_response_fails_without_dispatch(registry, response):
    llm = ScriptedLLM(response)

    result = await ReActEngine(llm, registry).run(USER_MESSAGES, allowed_tools={"add"})

    assert (result.status, result.reason, result.reply) == (
        RunStatus.FAILED, TerminationReason.INVALID_RESPONSE, None,
    )
    assert (result.model_calls, result.tool_calls) == (1, 0)


async def test_tool_call_ids_cannot_be_reused_within_a_run(registry):
    llm = ScriptedLLM(tools_requested(add_call("duplicate")), tools_requested(add_call("duplicate")))

    result = await ReActEngine(llm, registry).run(USER_MESSAGES, allowed_tools={"add"})

    assert (result.status, result.reason, result.model_calls, result.tool_calls) == (
        RunStatus.FAILED, TerminationReason.INVALID_RESPONSE, 2, 1,
    )


async def test_repeated_runs_have_independent_budgets_history_and_tool_binding(registry):
    llm = ScriptedLLM(
        tools_requested(add_call("same-id")), reply("第一轮"),
        tools_requested(add_call("same-id")), reply("第二轮"),
    )
    engine = ReActEngine(llm, registry)
    budget = TurnBudget(max_model_calls=2, max_tool_calls=1)
    second_messages = [{"role": "user", "content": "第二个请求"}]

    first = await engine.run(USER_MESSAGES, allowed_tools={"add"}, budget=budget)
    second = await engine.run(second_messages, budget=budget)

    assert (first.status, first.reply, first.model_calls, first.tool_calls) == (
        RunStatus.COMPLETED, "第一轮", 2, 1,
    )
    assert (second.status, second.reply, second.model_calls, second.tool_calls) == (
        RunStatus.COMPLETED, "第二轮", 2, 1,
    )
    assert llm.requests[2][0] == second_messages
    assert not llm.requests[2][1]
    assert json.loads(llm.requests[3][0][-1]["content"])["error"]["code"] == "unauthorized_tool"


async def test_concurrent_runs_keep_their_own_tool_binding_and_history(registry):
    both_started = asyncio.Barrier(2)

    class ConcurrentLLM:
        async def chat(self, messages, tools=None):
            if len(messages) == 1:
                await both_started.wait()
                return tools_requested(add_call("same-id"))

            assert len(messages) == 3
            prompt = messages[0]["content"]
            payload = json.loads(messages[2]["content"])
            observation = payload["result"]["sum"] if payload["ok"] else payload["error"]["code"]
            return reply(f"{prompt}: {observation}")

        async def aclose(self):
            pass

    engine = ReActEngine(ConcurrentLLM(), registry)
    budget = TurnBudget(max_model_calls=2, max_tool_calls=1)
    first, second = await asyncio.wait_for(
        asyncio.gather(
            engine.run(
                [{"role": "user", "content": "授权"}], allowed_tools={"add"}, budget=budget,
            ),
            engine.run([{"role": "user", "content": "未授权"}], budget=budget),
        ),
        timeout=2,
    )

    assert (first.status, first.reply, first.model_calls, first.tool_calls) == (
        RunStatus.COMPLETED, "授权: 5", 2, 1,
    )
    assert (second.status, second.reply, second.model_calls, second.tool_calls) == (
        RunStatus.COMPLETED, "未授权: unauthorized_tool", 2, 1,
    )
