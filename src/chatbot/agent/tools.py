from typing import Annotated

from pydantic import Field, StringConstraints, field_validator

from chatbot.entertainment import current_time, flip_coin, random_choice, roll_dice

from .tool_registry import ToolArguments, ToolRegistry


class AddArguments(ToolArguments):
    a: int
    b: int


class BoundedAddArguments(AddArguments):
    a: int = Field(ge=-10**12, le=10**12)
    b: int = Field(ge=-10**12, le=10**12)


async def _add(arguments: AddArguments) -> dict[str, int]:
    return {"sum": arguments.a + arguments.b}


def register_add_tool(registry: ToolRegistry) -> None:
    registry.register("add", "Add two integers and return their sum.", AddArguments, _add)


class DiceArguments(ToolArguments):
    count: int = Field(default=1, ge=1, le=10)
    sides: int = Field(default=6, ge=2, le=100)


class ChoiceArguments(ToolArguments):
    options: list[
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
    ] = Field(min_length=2, max_length=20)

    @field_validator("options")
    @classmethod
    def validate_distinct(cls, options: list[str]) -> list[str]:
        if len(set(options)) != len(options):
            raise ValueError("Options must be distinct.")
        return options


async def _time(_arguments: ToolArguments) -> dict[str, str]:
    return {"local_time": current_time()}


async def _dice(arguments: DiceArguments) -> dict[str, list[int] | int]:
    rolls = roll_dice(arguments.count, arguments.sides)
    return {"rolls": rolls, "total": sum(rolls)}


async def _coin(_arguments: ToolArguments) -> dict[str, str]:
    return {"side": flip_coin()}


async def _choose(arguments: ChoiceArguments) -> dict[str, str]:
    return {"choice": random_choice(arguments.options)}


QQ_TOOLS = frozenset({"add", "get_current_time", "roll_dice", "flip_coin", "random_choice"})


def build_qq_registry() -> ToolRegistry:
    registry = ToolRegistry(max_arguments_chars=4096, max_result_chars=1024)
    registry.register("add", "Add two integers and return their sum.", BoundedAddArguments, _add)
    registry.register("get_current_time", "Read the server's local time.", ToolArguments, _time)
    registry.register("roll_dice", "Roll dice and return each roll and the total.", DiceArguments, _dice)
    registry.register("flip_coin", "Flip one fair coin.", ToolArguments, _coin)
    registry.register("random_choice", "Choose uniformly among 2 to 20 distinct options.", ChoiceArguments, _choose)
    return registry
