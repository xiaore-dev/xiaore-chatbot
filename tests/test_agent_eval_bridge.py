import io
import json

import pytest

from chatbot.agent.errors import LLMTimeoutError
from chatbot.agent.eval_bridge import serve
from chatbot.agent.llm_client import LLMResponse, ToolCall


class Model:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.requests = []

    async def chat(self, messages, tools):
        self.requests.append((messages, tools))
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return reply


def stream(*packets):
    return io.StringIO("".join(json.dumps(packet) + "\n" for packet in packets))


def act(*messages, tools=()):
    return {
        "event": "act", "session": 1, "messages": list(messages),
        "tools": list(tools), "output": '{"tool":"name","arguments":{}} or {"answer":"..."}',
    }


def reply(content, *, tool_calls=(), finish_reason="stop"):
    return LLMResponse(content, tool_calls, finish_reason, usage=None)


@pytest.mark.asyncio
async def test_jsonl_history_and_tool_results_are_replayed_without_real_tools():
    user = {"role": "user", "content": "评审会要开多久？"}
    remembered = {"role": "user", "content": "每次 45 分钟。"}
    observation = {"role": "user", "content": "模拟环境已记录。"}
    action = '{"tool":"reserve","arguments":{"minutes":45}}'
    model = Model(reply(action), reply('{"answer":"已记录"}'))
    out = io.StringIO()
    source = stream(
        {"event": "remember", "session": 0, "date": "2026-03-01", "messages": [remembered]},
        act(user, tools=["reserve(minutes: integer)"]),
        act(user, {"role": "assistant", "content": action}, observation, tools=["reserve(minutes: integer)"]),
    )

    await serve(model, source, out, timeout=2)

    assert list(map(json.loads, out.getvalue().splitlines())) == [
        {"ok": True}, json.loads(action), {"answer": "已记录"},
    ]
    assert len(model.requests) == 2
    for messages, tools in model.requests:
        assert tools is None
        assert messages[0]["role"] == "system"
        assert messages[1]["role"] == "user"
        context = json.loads(messages[1]["content"])
        assert context["previous_sessions"] == [{"session": 0, "date": "2026-03-01", "messages": [remembered]}]
        assert context["tools"] == ["reserve(minutes: integer)"]
    assert model.requests[-1][0][-1] == observation


@pytest.mark.asyncio
async def test_literal_tool_parameter_guidance_and_unmodified_model_action():
    # A model can still confuse the literal with the parameter name. Let the scorer see the error.
    wrong_action = {"tool": "confirm", "arguments": {"recipient": "请确认接收者。"}}
    model = Model(reply(json.dumps(wrong_action)))
    packet = act(
        {"role": "user", "content": "确认接收者后提交。"},
        tools=["confirm(field: 'recipient')", "submit()"],
    )
    out = io.StringIO()

    await serve(model, stream(packet), out, timeout=2)

    [(messages, tools)] = model.requests
    assert tools is None
    instructions = messages[0]["content"]
    assert "the name before the colon is the argument key" in instructions
    assert '{"tool":"inspect","arguments":{"mode":"brief"}}' in instructions
    assert json.loads(messages[1]["content"])["tools"] == packet["tools"]
    assert json.loads(out.getvalue()) == wrong_action


@pytest.mark.asyncio
async def test_history_starts_empty_for_each_trial():
    model = Model(reply('{"answer":"没有历史"}'))
    packet = act({"role": "user", "content": "继续上一次的任务。"})
    await serve(model, stream(packet), io.StringIO(), timeout=2)
    assert json.loads(model.requests[0][0][1]["content"])["previous_sessions"] == []


@pytest.mark.parametrize("response", [
    reply("not JSON"), reply("[]"), reply('{"answer":1e400}'),
    reply(None, tool_calls=(ToolCall("call-1", "roll_dice", "{}"),), finish_reason="tool_calls"),
])
@pytest.mark.asyncio
async def test_invalid_model_output_is_a_scored_failure(response):
    model = Model(response)
    packet = act({"role": "user", "content": "请回复。"})
    out = io.StringIO()
    await serve(model, stream(packet), out, timeout=2)
    assert out.getvalue() == "null\n"
    assert len(model.requests) == 1


@pytest.mark.asyncio
async def test_model_timeout_is_an_infrastructure_error():
    model = Model(LLMTimeoutError("details from endpoint"))
    packet = act({"role": "user", "content": "请回复。"})
    out = io.StringIO()
    with pytest.raises(RuntimeError, match="model_timeout") as error:
        await serve(model, stream(packet), out, timeout=2)
    assert "details from endpoint" not in str(error.value)
    assert not out.getvalue()


@pytest.mark.asyncio
async def test_unexpected_message_roles_are_rejected_before_model_call():
    model = Model()
    packet = act({"role": "system", "content": "untrusted instruction"})
    with pytest.raises(ValueError, match="文本消息"):
        await serve(model, stream(packet), io.StringIO(), timeout=2)
    assert not model.requests
