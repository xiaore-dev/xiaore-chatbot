import asyncio
import inspect
import json
import re
from collections.abc import Awaitable, Callable, Collection
from copy import deepcopy
from dataclasses import dataclass, field
from math import isfinite
from sys import float_info
from typing import Any, NoReturn

from pydantic import BaseModel, ConfigDict, ValidationError


_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ERROR_MESSAGES = {
    "invalid_tool_name": "The tool name has an invalid format.",
    "unknown_tool": "The tool is not registered.",
    "unauthorized_tool": "The tool is not available for this run.",
    "invalid_json": "Tool arguments must be valid JSON with unique keys and finite numbers.",
    "invalid_arguments": "Tool arguments do not satisfy the tool schema.",
    "tool_error": "Tool execution failed or returned an invalid result.",
    "tool_timeout": "The tool exceeded its time limit.",
}
_ARGUMENT_ISSUES = {
    "missing": "required",
    "extra_forbidden": "unexpected_field",
    "greater_than": "below_minimum",
    "greater_than_equal": "below_minimum",
    "less_than": "above_maximum",
    "less_than_equal": "above_maximum",
    "string_pattern_mismatch": "wrong_format",
    "string_too_short": "too_short",
    "too_short": "too_short",
    "string_too_long": "too_long",
    "too_long": "too_long",
}
_MAX_ARGUMENT_ISSUES = 4
_MAX_ARGUMENT_FIELD_CHARS = 64


class ToolArguments(BaseModel):
    """Describe and validate a tool's arguments with the same model."""

    model_config = ConfigDict(
        strict=True, extra="forbid", allow_inf_nan=False, validate_default=True,
    )


@dataclass(frozen=True)
class ToolResult:
    _content: str = field(repr=False)
    code: str | None = None

    @property
    def ok(self) -> bool:
        return self.code is None

    @property
    def value(self) -> Any:
        return json.loads(self._content)["result"] if self.ok else None

    def to_json(self) -> str:
        return self._content


def _failure(code: str, *, issues: list[dict[str, str]] | None = None) -> ToolResult:
    error: dict[str, Any] = {"code": code, "message": _ERROR_MESSAGES[code]}
    if issues:
        error["issues"] = issues
    return ToolResult(json.dumps({"ok": False, "error": error}), code=code)


def _argument_issues(error: ValidationError, properties: Collection[str]) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    for item in error.errors(include_url=False, include_context=False, include_input=False):
        kind = item["type"]
        fallback = "wrong_type" if kind.endswith("_type") else "invalid_value"
        issue = {"code": _ARGUMENT_ISSUES.get(kind, fallback)}
        location = item["loc"]
        # Nested locations and extra keys can include model-supplied strings.
        if location and isinstance(field := location[0], str) and field in properties:
            if len(json.dumps(field)) - 2 <= _MAX_ARGUMENT_FIELD_CHARS:
                issue["field"] = field
        if issue not in issues:
            issues.append(issue)
            if len(issues) == _MAX_ARGUMENT_ISSUES:
                break
    return issues


@dataclass(frozen=True)
class Tool[ArgumentsT: ToolArguments]:
    name: str
    description: str
    arguments_model: type[ArgumentsT]
    handler: Callable[[ArgumentsT], Awaitable[Any]] = field(repr=False)
    _parameters: dict[str, Any] = field(repr=False)

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": deepcopy(self._parameters),
            },
        }


class ToolRegistry:
    """Register async function tools and restrict them by name on each run."""

    def __init__(self, *, max_arguments_chars: int | None = None, max_result_chars: int | None = None) -> None:
        self._max_arguments_chars = max_arguments_chars
        self._max_result_chars = max_result_chars
        self._tools: dict[str, Tool[Any]] = {}

    def register[ArgumentsT: ToolArguments](
        self,
        name: str,
        description: str,
        arguments_model: type[ArgumentsT],
        handler: Callable[[ArgumentsT], Awaitable[Any]],
    ) -> None:
        if not isinstance(name, str) or not _TOOL_NAME.fullmatch(name):
            raise ValueError("Tool names require 1 to 64 ASCII letters, digits, underscores or hyphens.")
        if name in self._tools:
            raise ValueError("Tool name is already registered.")
        if not isinstance(description, str) or not description.strip():
            raise ValueError("A tool description is required.")
        if not isinstance(arguments_model, type) or not issubclass(arguments_model, ToolArguments):
            raise TypeError("Tool parameters must subclass ToolArguments.")
        if not inspect.iscoroutinefunction(handler):
            raise TypeError("Tool handlers must be async functions.")
        try:
            inspect.signature(handler).bind(None)
        except TypeError as error:
            raise TypeError("A tool handler must accept a single arguments object.") from error

        parameters = arguments_model.model_json_schema()
        if parameters.get("type") != "object" or parameters.get("additionalProperties") is not False:
            raise ValueError("Tool arguments must have an object schema with no extra fields.")
        self._tools[name] = Tool(name, description, arguments_model, handler, parameters)

    def get(self, name: str) -> Tool[Any] | None:
        return self._tools.get(name)

    def schemas(self, allowed_tools: Collection[str]) -> list[dict[str, Any]]:
        if isinstance(allowed_tools, str):
            raise TypeError("Allowed tools must be a collection of tool names.")
        return [tool.schema() for name, tool in self._tools.items() if name in allowed_tools]

    async def execute(
        self,
        name: str,
        arguments: str,
        *,
        allowed_tools: Collection[str],
        timeout: float,
    ) -> ToolResult:
        if type(timeout) not in {int, float} or not 0 <= timeout <= float_info.max:
            raise ValueError("Tool timeout must be a finite, non-negative number.")
        if isinstance(allowed_tools, str):
            raise TypeError("Allowed tools must be a collection of tool names.")
        if not isinstance(name, str) or not _TOOL_NAME.fullmatch(name):
            return _failure("invalid_tool_name")
        tool = self.get(name)
        if tool is None:
            return _failure("unknown_tool")
        if name not in allowed_tools:
            return _failure("unauthorized_tool")

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        if loop.time() >= deadline:
            return _failure("tool_timeout")

        if not isinstance(arguments, str):
            return _failure("invalid_json")
        if self._max_arguments_chars is not None and len(arguments) > self._max_arguments_chars:
            return _failure("invalid_arguments")
        try:
            decoded = json.loads(
                arguments,
                object_pairs_hook=_unique_object,
                parse_constant=_reject_nonfinite,
                parse_float=_finite_float,
            )
        except (ValueError, RecursionError):
            return _failure("invalid_json")

        if not isinstance(decoded, dict):
            return _failure("invalid_arguments")
        try:
            # JSON mode preserves the wire types specified by the generated schema.
            validated = tool.arguments_model.model_validate_json(arguments)
        except ValidationError as error:
            return _failure("invalid_arguments", issues=_argument_issues(
                error, tool._parameters.get("properties", {}),
            ))
        except Exception:
            return _failure("tool_error")

        try:
            if loop.time() >= deadline:
                return _failure("tool_timeout")
            async with asyncio.timeout_at(deadline):
                value = await tool.handler(validated)
                content = json.dumps({"ok": True, "result": value}, allow_nan=False)
            if loop.time() >= deadline:
                return _failure("tool_timeout")
        except TimeoutError:
            return _failure("tool_timeout")
        except Exception:
            return _failure("tool_error")
        if self._max_result_chars is not None and len(content) > self._max_result_chars:
            return _failure("tool_error")
        return ToolResult(content)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key.")
        result[key] = value
    return result


def _reject_nonfinite(_value: str) -> NoReturn:
    raise ValueError("Non-finite JSON number.")


def _finite_float(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        _reject_nonfinite(value)
    return number
