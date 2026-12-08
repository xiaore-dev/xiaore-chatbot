from dataclasses import dataclass
from sys import float_info


@dataclass(frozen=True)
class TurnBudget:
    """Limits for one run. Time limits are in seconds."""

    max_model_calls: int = 8
    max_tool_calls: int = 12
    total_timeout: float = 60.0
    tool_timeout: float = 10.0

    def __post_init__(self) -> None:
        for name in ("max_model_calls", "max_tool_calls"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")

        for name in ("total_timeout", "tool_timeout"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not 0 < value <= float_info.max:
                raise ValueError(f"{name} must be a finite positive number")
