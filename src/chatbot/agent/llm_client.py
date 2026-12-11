import asyncio
import logging
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from json import JSONDecodeError
from typing import Any, Protocol, cast

from httpx2 import InvalidURL
from openai import (
    APIConnectionError,
    APIResponseValidationError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    DefaultAsyncHttpxClient,
    OpenAIError,
)
from openai.types.chat import ChatCompletionMessageParam, ChatCompletionToolUnionParam

from .config import AgentConfig
from .errors import (
    LLMAuthenticationError,
    LLMClientClosedError,
    LLMConfigurationError,
    LLMConnectionError,
    LLMError,
    LLMRateLimitError,
    LLMRequestError,
    LLMResponseError,
    LLMServerError,
    LLMTimeoutError,
)


_sdk_request_active = ContextVar("agent_sdk_request_active", default=False)
_sdk_traffic_loggers = (
    "openai._base_client",
    "openai._response",
    "openai._legacy_response",
    "httpx2",
    "httpcore2.connection",
    "httpcore2.http11",
    "httpcore2.http2",
    "httpcore2.proxy",
    "httpcore2.socks",
)


def _allow_sdk_log(_record: logging.LogRecord) -> bool:
    # SDK request IDs and transport debug headers may contain provider data.
    return not _sdk_request_active.get()


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class TokenUsage:
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


@dataclass(frozen=True)
class LLMResponse:
    content: str | None
    tool_calls: tuple[ToolCall, ...]
    finish_reason: str | None
    usage: TokenUsage | None
    reasoning_content: str | None = field(default=None, repr=False)

    def to_assistant_message(self) -> dict[str, Any]:
        """Serialize the assistant message for a later Chat Completions request."""
        message: dict[str, Any] = {"role": "assistant", "content": self.content}
        if self.reasoning_content is not None:
            message["reasoning_content"] = self.reasoning_content
        if self.tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments},
                }
                for call in self.tool_calls
            ]
        return message


class LLMClient(Protocol):
    async def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse: ...

    async def aclose(self) -> None: ...


class OpenAICompatibleClient:
    """Own the SDK client by default, or borrow an injected client's transport."""

    def __init__(
        self, config: AgentConfig, *, sdk_client: AsyncOpenAI | None = None,
        structured_output: bool = False, max_output_tokens: int | None = None,
    ) -> None:
        if not config.enabled:
            raise LLMConfigurationError("Agent 未启用。")

        self._structured_output = structured_output
        self._max_output_tokens = max_output_tokens
        self._model = config.model
        self._timeout = config.timeout
        self._owns_sdk = sdk_client is None
        self._closed = False
        for logger_name in _sdk_traffic_loggers:
            logging.getLogger(logger_name).addFilter(_allow_sdk_log)

        factory = AsyncOpenAI if sdk_client is None else sdk_client.with_options
        transport = {}
        if structured_output and sdk_client is None:
            transport["http_client"] = DefaultAsyncHttpxClient(follow_redirects=False)
        try:
            self._sdk = factory(
                api_key=config.api_key,
                base_url=config.base_url,
                timeout=config.timeout,
                max_retries=0 if structured_output else config.max_retries,
                **transport,
                # The SDK also reads OPENAI_CUSTOM_HEADERS. Agent auth takes precedence.
                default_headers={"Authorization": f"Bearer {config.api_key}"},
            )
        except (OpenAIError, InvalidURL, ValueError):
            pass
        else:
            return
        raise LLMConfigurationError("无法初始化模型客户端，请检查 Agent 配置。")

    async def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        if self._closed:
            raise LLMClientClosedError("模型客户端已关闭。")

        request_messages = cast(list[ChatCompletionMessageParam], deepcopy(messages))
        kwargs = {}
        if self._structured_output and tools:
            raise LLMRequestError("受限模型请求不允许工具。")
        if self._max_output_tokens is not None:
            kwargs["max_tokens"] = self._max_output_tokens
        if tools:
            kwargs["tools"] = cast(list[ChatCompletionToolUnionParam], deepcopy(tools))
        token = _sdk_request_active.set(True)
        try:
            async with asyncio.timeout(self._timeout):
                response = await self._sdk.chat.completions.create(
                    model=self._model, messages=request_messages, **kwargs,
                )
        except TimeoutError:
            error = LLMTimeoutError("模型请求超时。")
        except (JSONDecodeError, UnicodeDecodeError):
            error = LLMResponseError("模型响应无法解码为 JSON。")
        except OpenAIError as sdk_error:
            error = _translate_error(sdk_error)
        else:
            return _parse_response(response, structured_output=self._structured_output)
        finally:
            _sdk_request_active.reset(token)

        # Raise after leaving the handler so no SDK exception is chained.
        raise error

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._owns_sdk:
            await self._sdk.close()


def _parse_response(response: object, *, structured_output: bool = False) -> LLMResponse:
    choices = getattr(response, "choices", None)
    if not isinstance(choices, list) or not choices:
        raise LLMResponseError("模型响应缺少可用的 choices。")

    choice = choices[0]
    message = getattr(choice, "message", None)
    if getattr(message, "role", None) != "assistant":
        raise LLMResponseError("模型响应缺少有效的 assistant 消息。")

    if structured_output and (
        len(choices) != 1 or getattr(message, "function_call", None) is not None
        or getattr(message, "audio", None) is not None
    ):
        raise LLMResponseError("受限模型响应包含额外选择、函数调用或音频。")
    content = getattr(message, "content", None)
    if content is not None and not isinstance(content, str):
        raise LLMResponseError("模型响应的 content 类型无效。")

    finish_reason = getattr(choice, "finish_reason", None)
    if finish_reason is not None and not isinstance(finish_reason, str):
        raise LLMResponseError("模型响应的 finish_reason 类型无效。")

    tool_calls = _parse_tool_calls(getattr(message, "tool_calls", None))
    if finish_reason == "tool_calls" and not tool_calls:
        raise LLMResponseError("模型响应缺少声明的工具调用。")

    # MiniMax returns this extension separately and expects it back in tool history.
    reasoning_content = getattr(message, "reasoning_content", None)
    return LLMResponse(
        content=content,
        tool_calls=tool_calls,
        finish_reason=finish_reason,
        usage=_parse_usage(getattr(response, "usage", None)),
        reasoning_content=reasoning_content if not structured_output and isinstance(reasoning_content, str) else None,
    )


def _parse_tool_calls(calls: object) -> tuple[ToolCall, ...]:
    if calls is None:
        return ()
    if not isinstance(calls, list):
        raise LLMResponseError("模型响应的 tool_calls 不是数组。")

    result = []
    for call in calls:
        if getattr(call, "type", None) != "function":
            raise LLMResponseError("模型响应包含不受支持的工具调用类型。")
        call_id = getattr(call, "id", None)
        function = getattr(call, "function", None)
        name = getattr(function, "name", None)
        arguments = getattr(function, "arguments", None)
        if (
            not isinstance(call_id, str) or not call_id.strip()
            or not isinstance(name, str) or not name.strip()
            or not isinstance(arguments, str)
        ):
            raise LLMResponseError("模型响应包含无效的工具调用字段。")
        result.append(ToolCall(id=call_id, name=name, arguments=arguments))

    return tuple(result)


def _parse_usage(usage: object) -> TokenUsage | None:
    if usage is None:
        return None

    counts = (
        getattr(usage, "prompt_tokens", None),
        getattr(usage, "completion_tokens", None),
        getattr(usage, "total_tokens", None),
    )
    if any(type(count) is not int or count < 0 for count in counts):
        raise LLMResponseError("模型响应的 token 用量字段无效。")
    return TokenUsage(*counts)


def _translate_error(error: OpenAIError) -> LLMError:
    if isinstance(error, APITimeoutError):
        return LLMTimeoutError("模型请求超时。")
    if isinstance(error, APIConnectionError):
        return LLMConnectionError("无法连接模型服务。")
    if isinstance(error, APIResponseValidationError):
        return LLMResponseError("模型响应结构无效。", status_code=error.status_code)
    if isinstance(error, APIStatusError):
        status = error.status_code
        if status in (401, 403):
            return LLMAuthenticationError("模型服务认证失败或权限不足。", status_code=status)
        if status == 429:
            return LLMRateLimitError("模型服务触发限流。", status_code=status)
        if status >= 500:
            return LLMServerError("模型服务发生错误。", status_code=status)
        return LLMRequestError("模型服务拒绝了请求。", status_code=status)
    return LLMRequestError("模型请求失败。")
