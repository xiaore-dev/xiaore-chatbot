import json

import pytest
from pydantic import Field, field_validator

from chatbot.agent.tool_registry import ToolArguments, ToolRegistry
from chatbot.agent.tools import register_add_tool


class CountArguments(ToolArguments):
    count: int = Field(ge=1, le=3)


async def echo_count(arguments: CountArguments):
    return {"count": arguments.count}


@pytest.fixture
def registry():
    registry = ToolRegistry()
    registry.register("echo_count", "Echo a bounded integer.", CountArguments, echo_count)
    return registry


def test_duplicate_registration_keeps_original_handler(registry):
    original = registry.get("echo_count")

    with pytest.raises(ValueError):
        registry.register("echo_count", "Another description.", CountArguments, echo_count)

    assert original is not None
    assert registry.get("echo_count") is original
    assert registry.get("missing") is None


@pytest.mark.parametrize("name", ["", "invalid name", "x" * 65])
def test_registration_rejects_invalid_function_names(registry, name):
    with pytest.raises(ValueError):
        registry.register(name, "Invalid name.", CountArguments, echo_count)


def test_bound_schema_contains_execution_constraints_and_is_isolated(registry):
    register_add_tool(registry)

    schemas = registry.schemas({"echo_count"})

    assert len(schemas) == 1
    tool = schemas[0]
    assert tool["type"] == "function"
    assert tool["function"]["name"] == "echo_count"
    parameters = tool["function"]["parameters"]
    assert parameters["type"] == "object"
    assert parameters["required"] == ["count"]
    assert parameters["additionalProperties"] is False
    assert parameters["properties"]["count"]["type"] == "integer"
    assert parameters["properties"]["count"]["minimum"] == 1
    assert parameters["properties"]["count"]["maximum"] == 3
    parameters["properties"]["count"]["minimum"] = 0
    assert registry.schemas({"echo_count"})[0]["function"]["parameters"]["properties"]["count"][
        "minimum"
    ] == 1
    assert registry.schemas(set()) == []


@pytest.mark.asyncio
async def test_registry_returns_a_json_tool_result(registry):
    outcome = await registry.execute(
        "echo_count", '{"count":2}', allowed_tools={"echo_count"}, timeout=1,
    )

    assert outcome.ok is True
    assert json.loads(outcome.to_json()) == {"ok": True, "result": {"count": 2}}


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    '[]', '{}', '{"count":0}', '{"count":4}', '{"count":true}', '{"count":"2"}',
    '{"count":2,"extra":0}',
])
async def test_registry_rejects_values_outside_the_schema(registry, arguments):
    outcome = await registry.execute(
        "echo_count", arguments, allowed_tools={"echo_count"}, timeout=1,
    )

    assert outcome.ok is False
    assert outcome.code == "invalid_arguments"
    assert json.loads(outcome.to_json())["error"]["code"] == outcome.code


@pytest.mark.asyncio
async def test_registry_reports_only_safe_argument_corrections(registry):
    class FeedbackArguments(CountArguments):
        options: list[int]
        required_field: int
        label: str

        @field_validator("label")
        @classmethod
        def reject_label(cls, value):
            raise ValueError(f"private validator message: {value}")

    async def must_not_execute(_arguments):
        pytest.fail("Arguments that fail validation must not execute the tool.")

    registry.register("feedback", "Test argument feedback.", FeedbackArguments, must_not_execute)

    invalid = await registry.execute(
        "feedback", '{"count":0,"options":["private value",true],"label":"private label","extra":1}',
        allowed_tools={"feedback"}, timeout=1,
    )
    assert json.loads(invalid.to_json()) == {"ok": False, "error": {
        "code": "invalid_arguments",
        "message": "Tool arguments do not satisfy the tool schema.",
        "issues": [
            {"code": "below_minimum", "field": "count"},
            {"code": "wrong_type", "field": "options"},
            {"code": "required", "field": "required_field"},
            {"code": "invalid_value", "field": "label"},
        ],
    }}

    extra = await registry.execute(
        "echo_count", '{"count":2,"private_key":"private value"}',
        allowed_tools={"echo_count"}, timeout=1,
    )
    assert json.loads(extra.to_json()) == {"ok": False, "error": {
        "code": "invalid_arguments",
        "message": "Tool arguments do not satisfy the tool schema.",
        "issues": [{"code": "unexpected_field"}],
    }}


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", ['{"count":NaN}', '{"count":1,"count":2}'])
async def test_registry_rejects_nonstandard_or_ambiguous_json(registry, arguments):
    outcome = await registry.execute(
        "echo_count", arguments, allowed_tools={"echo_count"}, timeout=1,
    )

    assert outcome.ok is False
    assert outcome.code == "invalid_json"


@pytest.mark.asyncio
async def test_registry_does_not_report_unserializable_output_as_success(registry):
    async def not_json(arguments):
        return object()

    registry.register("not_json", "Return an unsupported value.", CountArguments, not_json)

    outcome = await registry.execute(
        "not_json", '{"count":2}', allowed_tools={"not_json"}, timeout=1,
    )

    assert outcome.ok is False
    assert json.loads(outcome.to_json())["error"]["code"] == "tool_error"
