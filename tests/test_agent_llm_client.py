import asyncio
import json
import logging
import traceback
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace

import httpx2 as httpx
import pytest
from openai import AsyncOpenAI

from chatbot.agent import llm_client
from chatbot.agent.config import AgentConfig
from chatbot.agent.errors import (
    LLMAuthenticationError,
    LLMClientClosedError,
    LLMConfigurationError,
    LLMConnectionError,
    LLMRateLimitError,
    LLMRequestError,
    LLMResponseError,
    LLMServerError,
    LLMTimeoutError,
)
from chatbot.agent.llm_client import LLMResponse, OpenAICompatibleClient, TokenUsage, ToolCall
from chatbot.social_context import SocialContext
from chatbot.social_reply import REPLY_MAX_OUTPUT_TOKENS, ReplyStatus, SocialReplyGenerator


pytestmark = pytest.mark.asyncio

API_KEY = "test-key-must-not-leak"
USER_TEXT = "用户消息不应出现在错误诊断中"
SERVICE_DETAIL = "供应商返回的敏感错误详情"


@pytest.fixture
def agent_config():
    return AgentConfig(
        enabled=True,
        api_key=API_KEY,
        base_url="http://127.0.0.1:8710/provider/v1",
        model="test-compatible-model",
        timeout=3.5,
        max_retries=0,
    )


def completion(message=None, *, finish_reason="stop", usage=None):
    response = {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "test-compatible-model",
        "choices": [{
            "index": 0,
            "finish_reason": finish_reason,
            "message": {"role": "assistant", "content": "你好"} if message is None else message,
        }],
    }
    if usage is not None:
        response["usage"] = usage
    return response


def function_call(call_id="call_1", name="roll_dice", arguments=' { "count": 2 }\n'):
    return {"type": "function", "id": call_id, "function": {"name": name, "arguments": arguments}}


@asynccontextmanager
async def mock_client(config, handler, *, default_headers=None, structured_output=False, max_output_tokens=None):
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with AsyncOpenAI(
        api_key="original-sdk-key",
        base_url="https://original.invalid/v1",
        timeout=52,
        max_retries=2,
        default_headers=default_headers,
        http_client=http_client,
    ) as sdk:
        client = OpenAICompatibleClient(
            config, sdk_client=sdk, structured_output=structured_output, max_output_tokens=max_output_tokens,
        )
        try:
            yield client
        finally:
            await client.aclose()


@pytest.mark.parametrize("tools", [None, []], ids=["unspecified", "empty"])
async def test_text_request_uses_config_and_omits_optional_tool_parameters(agent_config, tools):
    sent = []
    usage = {"prompt_tokens": 17, "completion_tokens": 4, "total_tokens": 21}

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json=completion(usage=usage))

    messages = [{"role": "system", "content": "回复简洁。"}, {"role": "user", "content": USER_TEXT}]
    async with mock_client(agent_config, handler) as client:
        if tools is None:
            response = await client.chat(messages)
        else:
            response = await client.chat(messages, tools=tools)

    assert response == LLMResponse("你好", (), "stop", TokenUsage(17, 4, 21))
    assert response.to_assistant_message() == {"role": "assistant", "content": "你好"}
    assert len(sent) == 1
    request = sent[0]
    assert request.method == "POST"
    assert str(request.url) == "http://127.0.0.1:8710/provider/v1/chat/completions"
    assert request.headers["Authorization"] == f"Bearer {API_KEY}"
    assert request.extensions["timeout"] == dict.fromkeys(("connect", "read", "write", "pool"), 3.5)
    assert json.loads(request.content) == {"model": agent_config.model, "messages": messages}


@pytest.mark.parametrize(
    "default_headers", [None, {"Authorization": "Bearer injected-token"}], ids=["ambient", "injected"],
)
async def test_agent_key_takes_precedence_over_conflicting_authorization(
    agent_config, monkeypatch, default_headers,
):
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "authorization: Bearer ambient-token")
    sent = []

    def handler(request):
        sent.append(request.headers["Authorization"])
        return httpx.Response(200, json=completion())

    async with mock_client(agent_config, handler, default_headers=default_headers) as client:
        await client.chat([{"role": "user", "content": USER_TEXT}])

    assert sent == [f"Bearer {API_KEY}"]


@pytest.mark.parametrize("call_count", [1, 2], ids=["single", "multiple"])
async def test_tool_call_round_trip_preserves_assistant_and_tool_messages(agent_config, call_count):
    calls = [
        function_call("call_01-a"),
        function_call("call_02-b", "choose", '{"options":["火锅","烧烤"]'),
    ]
    calls = calls[:call_count]
    assistant = {"role": "assistant", "content": None, "tool_calls": calls}
    responses = iter([completion(assistant, finish_reason="tool_calls"), completion()])
    posted = []

    def handler(request):
        posted.append(json.loads(request.content))
        return httpx.Response(200, json=next(responses))

    messages = [{"role": "system", "content": "可以调用工具。"}, {"role": "user", "content": USER_TEXT}]
    tools = [
        {
            "type": "function",
            "function": {
                "name": name,
                "parameters": {"type": "object", "properties": {"value": {"type": "integer"}}},
            },
        }
        for name in ("roll_dice", "choose")
    ]
    initial_messages = deepcopy(messages)
    initial_tools = deepcopy(tools)
    async with mock_client(agent_config, handler) as client:
        response = await client.chat(messages, tools=tools)
        assert response.content is None
        assert response.finish_reason == "tool_calls"
        assert response.usage is None
        assert response.tool_calls == tuple(
            ToolCall(call["id"], call["function"]["name"], call["function"]["arguments"]) for call in calls
        )
        assert response.to_assistant_message() == assistant
        tool_messages = [
            {"role": "tool", "tool_call_id": call["id"], "content": '{"ok":true}'} for call in calls
        ]
        continuation = [*messages, response.to_assistant_message(), *tool_messages]
        initial_continuation = deepcopy(continuation)
        final_response = await client.chat(continuation, tools=tools)

    assert final_response.content == "你好"
    assert posted == [
        {"model": agent_config.model, "messages": initial_messages, "tools": initial_tools},
        {"model": agent_config.model, "messages": initial_continuation, "tools": initial_tools},
    ]
    assert messages == initial_messages
    assert tools == initial_tools
    assert continuation == initial_continuation


@pytest.mark.parametrize(
    ("finish_reason", "content"), [("length", "截断的文字"), ("content_filter", None), (None, "你好")],
)
async def test_nullable_content_and_finish_reasons_are_preserved(agent_config, finish_reason, content):
    def handler(request):
        return httpx.Response(
            200, json=completion({"role": "assistant", "content": content}, finish_reason=finish_reason),
        )

    async with mock_client(agent_config, handler) as client:
        response = await client.chat([{"role": "user", "content": USER_TEXT}])

    assert response.finish_reason == finish_reason
    assert response.content == content
    assert response.tool_calls == ()
    assert response.usage is None


@pytest.mark.parametrize(
    "choices",
    [
        [],
        None,
        [{"index": 0, "finish_reason": "stop"}],
        [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": ["bad"]}}],
    ],
    ids=["empty-choices", "null-choices", "missing-message", "non-text-content"],
)
async def test_malformed_choices_are_reported_as_response_errors(agent_config, choices):
    def handler(request):
        return httpx.Response(200, json={**completion(), "choices": choices})

    async with mock_client(agent_config, handler) as client:
        with pytest.raises(LLMResponseError):
            await client.chat([{"role": "user", "content": USER_TEXT}])


@pytest.mark.parametrize(
    "tool_call",
    [
        {"type": "function", "function": {"name": "roll_dice", "arguments": "{}"}},
        function_call(call_id=" "),
        function_call(name=""),
        function_call(arguments={"count": 2}),
        {"type": "custom", "id": "call_custom", "custom": {"name": "raw", "input": "text"}},
    ],
    ids=["missing-id", "blank-id", "blank-name", "non-string-arguments", "non-function-type"],
)
async def test_malformed_function_calls_are_reported_as_response_errors(agent_config, tool_call):
    def handler(request):
        assistant = {"role": "assistant", "content": None, "tool_calls": [tool_call]}
        return httpx.Response(200, json=completion(assistant, finish_reason="tool_calls"))

    async with mock_client(agent_config, handler) as client:
        with pytest.raises(LLMResponseError):
            await client.chat([{"role": "user", "content": USER_TEXT}])


@pytest.mark.parametrize("content_type", ["application/json", "text/html"])
async def test_non_json_success_response_is_reported_without_provider_content(agent_config, content_type):
    def handler(request):
        return httpx.Response(200, text=f"<html>{SERVICE_DETAIL}</html>", headers={"content-type": content_type})

    async with mock_client(agent_config, handler) as client:
        with pytest.raises(LLMResponseError) as raised:
            await client.chat([{"role": "user", "content": USER_TEXT}])

    assert SERVICE_DETAIL not in "".join(traceback.format_exception(raised.value))


async def test_response_with_missing_declared_tool_calls_is_rejected(agent_config):
    def handler(request):
        assistant = {"role": "assistant", "content": None}
        return httpx.Response(200, json=completion(assistant, finish_reason="tool_calls"))

    async with mock_client(agent_config, handler) as client:
        with pytest.raises(LLMResponseError):
            await client.chat([{"role": "user", "content": USER_TEXT}])


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, LLMAuthenticationError), (403, LLMAuthenticationError), (429, LLMRateLimitError),
        (400, LLMRequestError), (500, LLMServerError), (503, LLMServerError),
    ],
)
async def test_http_status_mapping_is_safe_and_default_does_not_retry(agent_config, status, expected, caplog):
    sent = []
    caplog.set_level("DEBUG", logger="openai._base_client")

    def handler(request):
        sent.append(request)
        error_detail = f"{SERVICE_DETAIL} {API_KEY} {USER_TEXT}"
        return httpx.Response(status, json={"error": {"message": error_detail}})

    async with mock_client(agent_config, handler) as client:
        with pytest.raises(expected) as raised:
            await client.chat([{"role": "user", "content": USER_TEXT}])

    assert len(sent) == 1
    assert raised.value.status_code == status
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    diagnostic = "".join(traceback.format_exception(raised.value)) + repr(raised.value) + caplog.text
    for sensitive_value in (API_KEY, USER_TEXT, SERVICE_DETAIL, "Authorization"):
        assert sensitive_value not in diagnostic


async def test_sdk_debug_logging_excludes_provider_metadata_during_agent_requests(agent_config, caplog):
    caplog.set_level(logging.DEBUG)
    logger = logging.getLogger("openai._base_client")
    request_id = f"provider-echo-{API_KEY}"

    def handler(request):
        return httpx.Response(
            400,
            headers={"x-request-id": request_id},
            json={"error": {"message": f"{SERVICE_DETAIL} {USER_TEXT}"}},
        )

    async with mock_client(agent_config, handler) as client:
        with pytest.raises(LLMRequestError):
            await client.chat([{"role": "user", "content": USER_TEXT}])
    logger.debug("SDK log outside Agent request")

    assert "SDK log outside Agent request" in caplog.text
    for sensitive_value in (API_KEY, USER_TEXT, SERVICE_DETAIL, "Authorization"):
        assert sensitive_value not in caplog.text


@pytest.mark.parametrize(
    ("failure", "expected"),
    [(httpx.ConnectError, LLMConnectionError), (httpx.ReadTimeout, LLMTimeoutError)],
)
async def test_transport_error_is_converted_without_raw_diagnostics(agent_config, failure, expected):
    def handler(request):
        raise failure(f"{SERVICE_DETAIL} {API_KEY}", request=request)

    async with mock_client(agent_config, handler) as client:
        with pytest.raises(expected) as raised:
            await client.chat([{"role": "user", "content": USER_TEXT}])

    assert raised.value.status_code is None
    diagnostic = "".join(traceback.format_exception(raised.value))
    assert SERVICE_DETAIL not in diagnostic
    assert API_KEY not in diagnostic


async def test_explicit_sdk_retry_setting_is_applied(agent_config):
    responses = iter([
        httpx.Response(503, json={"error": {"message": "temporarily unavailable"}}, headers={"retry-after-ms": "1"}),
        httpx.Response(200, json=completion()),
    ])
    sent = []

    def handler(request):
        sent.append(request)
        return next(responses)

    async with mock_client(replace(agent_config, max_retries=1), handler) as client:
        response = await client.chat([{"role": "user", "content": USER_TEXT}])

    assert response.content == "你好"
    assert len(sent) == 2
    assert sent[0].content == sent[1].content


async def test_request_deadline_applies_to_the_whole_async_call(agent_config):
    request_started = asyncio.Event()

    async def handler(request):
        request_started.set()
        await asyncio.Event().wait()
        raise AssertionError("Mock transport should have been cancelled")

    async with mock_client(replace(agent_config, timeout=0.2), handler) as client:
        with pytest.raises(LLMTimeoutError) as raised:
            await asyncio.wait_for(client.chat([{"role": "user", "content": USER_TEXT}]), timeout=2)

    assert request_started.is_set()
    assert raised.value.status_code is None


async def test_chat_keeps_asyncio_cancellation(agent_config):
    request_started = asyncio.Event()
    response_wait = asyncio.Event()

    async def handler(request):
        request_started.set()
        await response_wait.wait()
        return httpx.Response(200, json=completion())

    async with mock_client(agent_config, handler) as client:
        task = asyncio.create_task(client.chat([{"role": "user", "content": USER_TEXT}]))
        try:
            await asyncio.wait_for(request_started.wait(), timeout=2)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


async def test_borrowed_sdk_remains_open_after_wrapper_close(agent_config):
    def handler(request):
        return httpx.Response(200, json=completion())

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with AsyncOpenAI(api_key="caller-owned-key", http_client=http_client) as sdk:
        client = OpenAICompatibleClient(agent_config, sdk_client=sdk)
        await client.aclose()
        await client.aclose()

        with pytest.raises(LLMClientClosedError):
            await client.chat([{"role": "user", "content": USER_TEXT}])
        assert not sdk.is_closed()
        assert not http_client.is_closed

    assert http_client.is_closed


async def test_owned_sdk_is_reused_and_closed(agent_config, monkeypatch):
    created = []
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json=completion())

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    def make_sdk(**kwargs):
        sdk = AsyncOpenAI(**kwargs, http_client=http_client)
        created.append(sdk)
        return sdk

    monkeypatch.setattr(llm_client, "AsyncOpenAI", make_sdk)
    client = OpenAICompatibleClient(agent_config)
    try:
        for _ in range(2):
            assert (await client.chat([{"role": "user", "content": USER_TEXT}])).content == "你好"
    finally:
        await client.aclose()
    await client.aclose()

    assert len(created) == 1
    assert len(sent) == 2
    assert created[0].is_closed()
    assert http_client.is_closed


async def test_disabled_configuration_does_not_construct_sdk(monkeypatch):
    def unexpected_sdk(**kwargs):
        raise AssertionError("Disabled Agent must not initialize the SDK")

    monkeypatch.setattr(llm_client, "AsyncOpenAI", unexpected_sdk)

    with pytest.raises(LLMConfigurationError):
        OpenAICompatibleClient(AgentConfig())


@pytest.mark.parametrize("status", [429, 500])
async def test_classification_transport_has_zero_retries_and_no_tools(agent_config, status):
    requests = []

    def transport(request):
        requests.append(json.loads(request.content))
        return httpx.Response(status, json={"error": {"message": SERVICE_DETAIL}})

    messages = [{"role": "system", "content": "classify"}, {"role": "user", "content": USER_TEXT}]
    async with mock_client(replace(agent_config, max_retries=3), transport, structured_output=True) as client:
        with pytest.raises(LLMRateLimitError if status == 429 else LLMServerError):
            await client.chat(messages)
        with pytest.raises(LLMRequestError):
            await client.chat(messages, [{"type": "function"}])
    assert requests == [{"model": agent_config.model, "messages": messages}]


@pytest.mark.parametrize(("base_url", "model", "structured_output", "max_output_tokens"), [
    pytest.param("https://api.minimax.cn/v1", "MiniMax-M3.1-Flash", True, None, id="minimax-cn-decision"),
    pytest.param("https://api.minimax.io/v1", "MiniMax-M3.1-Flash", True, None, id="minimax-io-decision"),
    pytest.param("https://api.minimax.cn/v1", "MiniMax-M3", True, None, id="other-model"),
    pytest.param("https://compatible.example.test/v1", "MiniMax-M3.1-Flash", True, None, id="other-host"),
    pytest.param("https://api.minimax.cn/v1", "MiniMax-M3.1-Flash", True, REPLY_MAX_OUTPUT_TOKENS, id="social-reply"),
    pytest.param("https://api.minimax.cn/v1", "MiniMax-M3.1-Flash", False, None, id="agent"),
])
async def test_request_sends_output_token_cap_only_when_explicitly_configured(
    agent_config, base_url, model, structured_output, max_output_tokens,
):
    requests = []

    def transport(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=completion())

    config = replace(agent_config, base_url=base_url, model=model)
    messages = [{"role": "user", "content": USER_TEXT}]
    async with mock_client(
        config, transport, structured_output=structured_output, max_output_tokens=max_output_tokens,
    ) as client:
        await client.chat(messages)

    expected = {"model": model, "messages": messages}
    if max_output_tokens is not None:
        expected["max_tokens"] = max_output_tokens
    assert requests == [expected]


@pytest.mark.parametrize("legacy_call", [False, True])
async def test_classification_transport_discards_reasoning_and_rejects_legacy_function(agent_config, legacy_call):
    content = '{"action":"silent","reason":"uncertain"}'
    message = {"role": "assistant", "content": content, "reasoning_content": SERVICE_DETAIL}
    if legacy_call:
        message["function_call"] = {"name": "add", "arguments": "{}"}

    async with mock_client(
        agent_config, lambda request: httpx.Response(200, json=completion(message)), structured_output=True,
    ) as client:
        if legacy_call:
            with pytest.raises(LLMResponseError):
                await client.chat([{"role": "user", "content": USER_TEXT}])
        else:
            response = await client.chat([{"role": "user", "content": USER_TEXT}])
            assert response.content == content and response.reasoning_content is None


@pytest.mark.parametrize(("result_kind", "expected"), [
    ("text", ReplyStatus.SEND),
    ("audio", ReplyStatus.INVALID_OUTPUT),
    ("legacy_call", ReplyStatus.INVALID_OUTPUT),
    ("extra_choice", ReplyStatus.INVALID_OUTPUT),
    ("retryable_error", ReplyStatus.MODEL_ERROR),
])
async def test_reply_generation_transport_is_capped_toolless_and_never_retries(agent_config, result_kind, expected):
    requests = []
    text = "在终端运行 pwd。"

    def transport(request):
        requests.append(json.loads(request.content))
        if result_kind == "retryable_error":
            return httpx.Response(500, json={"error": {"message": SERVICE_DETAIL}})
        message = {"role": "assistant", "content": json.dumps({"action": "send", "text": text})}
        if result_kind == "audio":
            message["audio"] = {"id": "audio_1", "data": "YQ==", "transcript": "hi", "expires_at": 1700000000}
        if result_kind == "legacy_call":
            message["function_call"] = {"name": "lookup", "arguments": "{}"}
        response = completion(message)
        if result_kind == "extra_choice":
            response["choices"].append({**response["choices"][0], "index": 1})
        return httpx.Response(200, json=response)

    payload = json.dumps({"candidate": {"text": USER_TEXT}, "background": []})
    context = SocialContext(payload, 1, 1, len(USER_TEXT), len(payload.encode()))
    async with mock_client(
        replace(agent_config, max_retries=3), transport,
        structured_output=True, max_output_tokens=REPLY_MAX_OUTPUT_TOKENS,
    ) as client:
        result = await SocialReplyGenerator(client, max_reply_chars=300, timeout_seconds=8).generate(
            context, remaining_seconds=12,
        )
    assert result.status is expected and result.model_calls == 1
    assert result.text == (text if expected is ReplyStatus.SEND else None)
    [request] = requests
    assert request.keys() == {"model", "messages", "max_tokens"}
    assert request["max_tokens"] == REPLY_MAX_OUTPUT_TOKENS
    assert request["messages"][1] == {"role": "user", "content": context.payload}
