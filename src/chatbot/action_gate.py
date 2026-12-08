"""Authorize an active reply and account for bounded group delivery attempts."""

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from threading import Lock
from time import monotonic
from typing import Literal

from .group_context import GroupKey, _valid_key
from .perception import SocialConfigurationError, read_social_allowlist, read_social_number
from .social_decision import DecisionAction, DecisionReason, SocialDecision
from .social_gate import SocialCandidate


_HOUR = 3600

type ActionGateReason = Literal[
    "disabled", "unauthorized", "invalid_candidate", "invalid_decision", "expired",
    "blocked_by_explicit_task", "busy", "duplicate", "cooldown", "group_rate_limited",
    "global_rate_limited", "capacity_exceeded", "accepted",
]


@dataclass(frozen=True, slots=True)
class ActiveConfig:
    group_allowlist: frozenset[int] = field(default=frozenset(), repr=False)
    settle_seconds: float = 1.5
    cooldown_seconds: float = 300.0
    max_per_group_hour: int = 2
    max_global_hour: int = 12
    max_reply_chars: int = 300
    reply_timeout_seconds: float = 8.0
    max_age_seconds: float = 20.0

    def __post_init__(self) -> None:
        if (
            not isinstance(self.group_allowlist, frozenset) or len(self.group_allowlist) > 256
            or any(type(group) is not int or not 0 < group < 2**63 for group in self.group_allowlist)
        ):
            raise SocialConfigurationError("SOCIAL_ACTIVE_GROUP_ALLOWLIST 必须包含至多 256 个有效群号")
        for name, minimum, maximum in (
            ("settle_seconds", 0, 10), ("cooldown_seconds", 0, _HOUR),
            ("reply_timeout_seconds", 0, 60), ("max_age_seconds", 0, 60),
            ("max_per_group_hour", 1, 60), ("max_global_hour", 1, 120), ("max_reply_chars", 1, 1000),
        ):
            value = getattr(self, name)
            allowed_types = (int, float) if minimum == 0 else (int,)
            if (
                type(value) not in allowed_types or not minimum <= value <= maximum
                or (value == 0 and name != "settle_seconds")
            ):
                raise SocialConfigurationError(f"SOCIAL_ACTIVE_{name.upper()} 超出允许范围")

    @classmethod
    def from_settings(cls, settings: Mapping[str, str | None]) -> "ActiveConfig":
        defaults = cls()

        def number[N: (float, int)](name: str, default: N, convert: type[N]) -> N:
            return read_social_number(settings, "SOCIAL_ACTIVE_" + name, default, convert)

        return cls(
            group_allowlist=read_social_allowlist(settings, "SOCIAL_ACTIVE_GROUP_ALLOWLIST"),
            settle_seconds=number("SETTLE_SECONDS", defaults.settle_seconds, float),
            cooldown_seconds=number("COOLDOWN_SECONDS", defaults.cooldown_seconds, float),
            max_per_group_hour=number("MAX_PER_GROUP_HOUR", defaults.max_per_group_hour, int),
            max_global_hour=number("MAX_GLOBAL_HOUR", defaults.max_global_hour, int),
            max_reply_chars=number("MAX_REPLY_CHARS", defaults.max_reply_chars, int),
            reply_timeout_seconds=number("REPLY_TIMEOUT_SECONDS", defaults.reply_timeout_seconds, float),
            max_age_seconds=number("MAX_AGE_SECONDS", defaults.max_age_seconds, float),
        )


@dataclass(frozen=True, slots=True)
class ActionGateResult:
    reason: ActionGateReason
    cooldown_remaining: float = 0.0
    group_used: int = 0
    global_used: int = 0
    tracked_groups: int = 0

    @property
    def allowed(self) -> bool:
        return self.reason == "accepted"


@dataclass(frozen=True, slots=True)
class _Attempt:
    at: float
    key: GroupKey = field(repr=False)
    message_id: int = field(repr=False)


class ActionGate:
    """An advisory check at generation, followed by atomic accounting at send."""

    def __init__(
        self, config: ActiveConfig, *, decision_ttl: float = 10.0,
        clock: Callable[[], float] = monotonic, max_tracked_groups: int = 64,
    ) -> None:
        if type(decision_ttl) not in (int, float) or not 0 < decision_ttl <= 60:
            raise ValueError("Invalid social decision TTL.")
        if type(max_tracked_groups) is not int or not 1 <= max_tracked_groups <= 256:
            raise ValueError("Invalid active group capacity.")
        self._config = config
        self._decision_ttl = decision_ttl
        self._clock = clock
        self._max_tracked_groups = max_tracked_groups
        self._lock = Lock()
        self._attempts: deque[_Attempt] = deque()

    def evaluate(
        self, candidate: SocialCandidate, decision: SocialDecision | None, *, active: bool,
        authorized: bool, explicit_conflict: bool = False, social_conflict: bool = False,
        record_attempt: bool = False, decided_at: float | None = None,
    ) -> ActionGateResult:
        if active is not True:
            return ActionGateResult("disabled")
        if (
            type(candidate) is not SocialCandidate or type(candidate.key) is not GroupKey
            or not _valid_key(candidate.key) or type(candidate.message_id) is not int
            or not -(2**63) <= candidate.message_id < 2**63
            or candidate.rule not in ("open_help", "open_knowledge", "open_skill")
            or type(candidate.context_revision) is not int or candidate.context_revision <= 0
            or type(candidate.created_at) not in (int, float)
        ):
            return ActionGateResult("invalid_candidate")
        config = self._config
        if authorized is not True or candidate.key.chat_id not in config.group_allowlist:
            return ActionGateResult("unauthorized")
        if (
            type(decision) is not SocialDecision or decision.action is not DecisionAction.RESPOND
            or decision.reason is not DecisionReason.UNANSWERED
        ):
            return ActionGateResult("invalid_decision")
        if explicit_conflict:
            return ActionGateResult("blocked_by_explicit_task")
        if social_conflict:
            return ActionGateResult("busy")

        with self._lock:
            now = self._clock()
            completed_at = now if decided_at is None else decided_at
            if (
                type(completed_at) not in (int, float) or not candidate.created_at <= completed_at <= now
                or completed_at - candidate.created_at >= self._decision_ttl
                or now - candidate.created_at >= config.max_age_seconds
            ):
                return ActionGateResult("expired")
            self._prune(now)
            groups = {attempt.key for attempt in self._attempts}
            history = [attempt for attempt in self._attempts if attempt.key == candidate.key]
            remaining = max(0.0, history[-1].at + config.cooldown_seconds - now) if history else 0.0
            budget = ActionGateResult("accepted", remaining, len(history), len(self._attempts), len(groups))
            if any(attempt.message_id == candidate.message_id for attempt in history):
                return replace(budget, reason="duplicate")
            if remaining > 0:
                return replace(budget, reason="cooldown")
            if budget.group_used >= config.max_per_group_hour:
                return replace(budget, reason="group_rate_limited")
            if budget.global_used >= config.max_global_hour:
                return replace(budget, reason="global_rate_limited")
            if not history and budget.tracked_groups >= self._max_tracked_groups:
                return replace(budget, reason="capacity_exceeded")
            if not record_attempt:
                return budget

            self._attempts.append(_Attempt(now, candidate.key, candidate.message_id))
            return ActionGateResult(
                "accepted", config.cooldown_seconds, budget.group_used + 1, budget.global_used + 1,
                budget.tracked_groups + int(not history),
            )

    def prune(self) -> None:
        with self._lock:
            self._prune(self._clock())

    def clear(self) -> None:
        with self._lock:
            self._attempts.clear()

    def _prune(self, now: float) -> None:
        while self._attempts and now - self._attempts[0].at >= _HOUR:
            self._attempts.popleft()
