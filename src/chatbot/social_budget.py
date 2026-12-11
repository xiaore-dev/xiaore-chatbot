"""Budget policy values shared by preview and existing runtime ledgers."""

from dataclasses import dataclass
from typing import Literal


type RateRejection = Literal["group_rate_limited", "global_rate_limited"]


@dataclass(frozen=True, slots=True)
class HourlyLimit:
    per_group: int
    global_limit: int

    def __post_init__(self) -> None:
        if any(type(value) is not int or value < 0 for value in (self.per_group, self.global_limit)):
            raise ValueError("Hourly limits must be nonnegative integers.")

    def rejection(self, group_used: int, global_used: int) -> RateRejection | None:
        """Inspect an existing rolling ledger without claiming quota."""
        if group_used >= self.per_group:
            return "group_rate_limited"
        if global_used >= self.global_limit:
            return "global_rate_limited"
        return None


@dataclass(frozen=True, slots=True)
class SendBudget:
    attempts: HourlyLimit
    ordinary_cooldown_seconds: float
    continuation_cooldown_seconds: float

    def __post_init__(self) -> None:
        if any(
            type(seconds) not in (int, float) or not 0 <= seconds <= 3600
            for seconds in (self.ordinary_cooldown_seconds, self.continuation_cooldown_seconds)
        ):
            raise ValueError("Invalid send budget cooldown.")


@dataclass(frozen=True, slots=True)
class SoftBudgetPlan:
    profile: str
    activity_level: str | None
    reason: str
    classifications: HourlyLimit
    sends: SendBudget | None
    adaptive: bool


@dataclass(frozen=True, slots=True)
class BudgetCheck:
    stage: Literal["classification", "before_generation", "before_send"]
    plan: SoftBudgetPlan
    limit: HourlyLimit
    used: HourlyLimit
    reason: str
    cooldown_seconds: float | None = None
