import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest

from chatbot.agent.errors import LLMResponseError, LLMTimeoutError
from chatbot.agent.llm_client import LLMResponse, TokenUsage, ToolCall
from chatbot.social_context import SocialContext
from chatbot.social_decision import DECISION_PROMPT
from chatbot.social_reply import (
    REPLY_MAX_OUTPUT_TOKENS,
    REPLY_PROMPT,
    ReplyStatus,
    SocialReplyGenerator,
    validate_reply,
)


SAMPLES = json.loads((Path(__file__).resolve().parents[1] / "resources/social_active_samples.json").read_text())
RESPONSE = LLMResponse('{"action":"send","text":"可以使用 pwd。"}', (), "stop", TokenUsage(50, 20, 70))
CONTEXT = SocialContext('{"candidate":{"text":"谁能帮我找方法？"},"background":[]}', 5, 1, 9, 71)


class FakeClock:
    now = 0.0

    def __call__(self):
        return self.now


class MockLLM:
    def __init__(self, response=RESPONSE, *, error=None, waiting=False):
        self.response = response
        self.error = error
        self.waiting = waiting
        self.called = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = []
        self.closed = False

    async def chat(self, messages, tools=None):
        self.calls.append((messages, tools))
        self.called.set()
        if self.waiting:
            await self.release.wait()
        if self.error is not None:
            raise self.error
        return self.response

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("sample", SAMPLES, ids=[sample["id"] for sample in SAMPLES])
@pytest.mark.asyncio
async def test_synthetic_generation_uses_only_the_decision_snapshot(sample):
    payload = json.dumps({key: sample[key] for key in ("candidate", "background")}, ensure_ascii=False)
    context = SocialContext(payload, 5, 1, len(sample["candidate"]["text"]), len(payload.encode()))
    client = MockLLM(replace(RESPONSE, content=json.dumps(sample["generated"], ensure_ascii=False)))
    generator = SocialReplyGenerator(client, max_reply_chars=300, timeout_seconds=8)

    result = await generator.generate(context, remaining_seconds=12)

    assert result.status == sample["expected_generation"]
    assert result.model_calls == 1 and result.usage == RESPONSE.usage
    assert len(client.calls) == 1
    messages, tools = client.calls[0]
    assert tools is None and len(messages) == 2
    assert REPLY_PROMPT in messages[0]["content"] and DECISION_PROMPT not in messages[0]["content"]
    assert messages[1] == {"role": "user", "content": context.payload}
    assert messages[1]["content"].count(sample["candidate"]["text"]) == 1
    if (later := sample.get("arrived_during_generation")) is not None:
        assert later["text"] not in messages[1]["content"]
    assert sample["candidate"]["text"] not in repr(result)
    if result.status is ReplyStatus.SEND:
        assert result.text == sample["generated"]["text"]
        assert result.text not in repr(result)
    else:
        assert result.text is None


@pytest.mark.parametrize("content", [
    None,
    " ```json\n{}\n``` ",
    '{"action":"send","text":"建议"} trailing',
    '[]',
    '{"action":true}',
    '{"action":"respond","text":"建议"}',
    '{"action":"send"}',
    '{"action":"silent","text":"建议"}',
    '{"action":"send","action":"send","text":"建议"}',
    '{"action":"send","text":"建议","tool_calls":[]}',
    '{"action":"send","text":[{"type":"at","data":{"qq":"all"}}]}',
    '{"action":"send","text":{"type":"image","url":"file"}}',
    '{"action":"send","text":NaN}',
    '{"action":"send","text":null}',
    '{"action":"send","text":""}',
    '{"action":"send","text":" \\n　 "}',
    '{"action":"send","text":"abcd"}',
    '{"action":"send","text":" a b "}',
    '{"action":"send","text":"\\u0000"}',
    '{"action":"send","text":"\\udc00"}',
    '{"action":"send","text":"[cq:at,qq=all]"}',
    '{"action":"silent"}' + " " * 16384,
])
def test_strict_reply_contract_rejects_invalid_content(content):
    with pytest.raises(ValueError):
        validate_reply(replace(RESPONSE, content=content), max_reply_chars=3)


@pytest.mark.parametrize("fields", [
    {"tool_calls": (ToolCall("1", "search", "{}"),)},
    {"finish_reason": "length"},
    {"finish_reason": None},
    {"usage": TokenUsage(1, REPLY_MAX_OUTPUT_TOKENS + 1, REPLY_MAX_OUTPUT_TOKENS + 2)},
])
def test_reply_rejects_incomplete_tool_and_over_budget_model_responses(fields):
    with pytest.raises(ValueError):
        validate_reply(replace(RESPONSE, **fields), max_reply_chars=300)


def test_text_permits_ordinary_unicode_and_punctuation_at_the_character_limit():
    content = '{"action":"send","text":" @张三\\n🙂 "}'
    assert validate_reply(replace(RESPONSE, content=content), max_reply_chars=7) == "@张三\n🙂"


@pytest.mark.asyncio
@pytest.mark.parametrize(("response", "error", "status"), [
    (replace(RESPONSE, content="not JSON"), None, ReplyStatus.INVALID_OUTPUT),
    (RESPONSE, LLMResponseError("sensitive response"), ReplyStatus.INVALID_OUTPUT),
    (RESPONSE, LLMTimeoutError("sensitive response"), ReplyStatus.TIMEOUT),
    (RESPONSE, OSError("sensitive response"), ReplyStatus.MODEL_ERROR),
])
async def test_generator_never_retries_or_exposes_model_errors(response, error, status):
    client = MockLLM(response, error=error)
    generator = SocialReplyGenerator(client, max_reply_chars=300, timeout_seconds=8)

    result = await generator.generate(CONTEXT, remaining_seconds=12)

    assert result.status is status and result.text is None
    assert len(client.calls) == result.model_calls == 1
    assert "sensitive response" not in repr(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining_seconds", [8, 1])
async def test_generation_honors_the_earlier_deadline(remaining_seconds):
    clock = FakeClock()
    client = MockLLM(waiting=True)
    generator = SocialReplyGenerator(client, max_reply_chars=300, timeout_seconds=2, clock=clock)
    task = asyncio.create_task(generator.generate(CONTEXT, remaining_seconds=remaining_seconds))
    await client.called.wait()
    clock.now = min(2, remaining_seconds)
    client.release.set()

    result = await task

    assert result.status is ReplyStatus.TIMEOUT and result.usage == RESPONSE.usage
    assert result.model_calls == 1 and result.latency == clock.now and result.text is None


@pytest.mark.asyncio
async def test_expired_generation_skips_model_and_external_cancellation_propagates():
    client = MockLLM(waiting=True)
    generator = SocialReplyGenerator(client, max_reply_chars=300, timeout_seconds=8)
    result = await generator.generate(CONTEXT, remaining_seconds=0)
    assert result.status is ReplyStatus.TIMEOUT and result.model_calls == 0 and not client.calls

    task = asyncio.create_task(generator.generate(CONTEXT, remaining_seconds=8))
    await client.called.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await generator.aclose()
    assert client.closed and len(client.calls) == 1
