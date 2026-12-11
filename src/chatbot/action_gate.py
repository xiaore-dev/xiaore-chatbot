"""Authorize an active reply and account for bounded group delivery attempts."""

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from threading import Lock
from time import monotonic
from typing import Literal

from .continuation import ContinuationCandidate, ContinuationConfig
from .conversation_decision import MAX_TARGETS, ConversationDecision
from .group_context import GroupKey, _valid_key
from .observation_runtime import ObservationCandidate
from .perception import SocialConfigurationError, read_social_allowlist, read_social_flag, read_social_number
from .social_decision import DecisionAction, DecisionReason, SocialDecision
from .social_gate import SocialCandidate
from .social_budget import SendBudget


_HOUR = 3600
CONVERSATION_DECISION_TTL = 10.0
CONVERSATION_MAX_AGE = 20.0

type ActionGateReason = Literal[
    "disabled", "unauthorized", "invalid_candidate", "invalid_decision", "expired",
    "blocked_by_explicit_task", "busy", "duplicate", "cooldown", "group_rate_limited",
    "global_rate_limited", "capacity_exceeded", "accepted",
]


def _valid_allowlist(groups: object) -> bool:
    return (
        isinstance(groups, frozenset) and len(groups) <= 256
        and all(type(group) is int and 0 < group < 2**63 for group in groups)
    )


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
        if not _valid_allowlist(self.group_allowlist):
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
                or (value == 0 and name not in ("settle_seconds", "cooldown_seconds"))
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
class ConversationActiveConfig:
    enabled: bool = False
    reply_transfer_group_allowlist: frozenset[int] = field(default=frozenset(), repr=False)
    group_allowlist: frozenset[int] = field(default=frozenset(), repr=False)

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise SocialConfigurationError("SOCIAL_CONVERSATION_ACTIVE_ENABLED 必须是布尔值")
        for setting, groups in (
            ("SOCIAL_CONVERSATION_REPLY_TRANSFER_GROUP_ALLOWLIST", self.reply_transfer_group_allowlist),
            ("SOCIAL_CONVERSATION_ACTIVE_GROUP_ALLOWLIST", self.group_allowlist),
        ):
            if not _valid_allowlist(groups):
                raise SocialConfigurationError(f"{setting} 必须包含至多 256 个有效群号")

    @classmethod
    def from_settings(cls, settings: Mapping[str, str | None]) -> "ConversationActiveConfig":
        return cls(
            enabled=read_social_flag(settings, "SOCIAL_CONVERSATION_ACTIVE_ENABLED"),
            reply_transfer_group_allowlist=read_social_allowlist(
                settings, "SOCIAL_CONVERSATION_REPLY_TRANSFER_GROUP_ALLOWLIST",
            ),
            group_allowlist=read_social_allowlist(settings, "SOCIAL_CONVERSATION_ACTIVE_GROUP_ALLOWLIST"),
        )


@dataclass(slots=True, repr=False)
class ConversationAdmission:
    """Job-local admission issued by the active gate before classification."""

    _owner: object
    _candidate: ObservationCandidate
    _issued_at: float
    _decision: ConversationDecision | None = None


@dataclass(frozen=True, slots=True)
class ActionGateResult:
    reason: ActionGateReason
    cooldown_remaining: float = 0.0
    group_used: int = 0
    global_used: int = 0
    tracked_groups: int = 0
    soft_limited: bool = False

    @property
    def allowed(self) -> bool:
        return self.reason == "accepted"


@dataclass(frozen=True, slots=True)
class _Attempt:
    at: float
    key: GroupKey = field(repr=False)
    identity: int | str = field(repr=False)


class ActionGate:
    """An advisory check at generation, followed by atomic accounting at send."""

    def __init__(
        self, config: ActiveConfig, *, decision_ttl: float = 10.0,
        clock: Callable[[], float] = monotonic, max_tracked_groups: int = 64,
        conversation_active: ConversationActiveConfig | None = None,
        continuation: ContinuationConfig | None = None,
    ) -> None:
        if type(decision_ttl) not in (int, float) or not 0 < decision_ttl <= 60:
            raise ValueError("Invalid social decision TTL.")
        if type(max_tracked_groups) is not int or not 1 <= max_tracked_groups <= 256:
            raise ValueError("Invalid active group capacity.")
        self._config = config
        self._conversation_active = conversation_active
        self._continuation = continuation
        self._conversation_owner = object()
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
            return self._account_attempt(candidate.key, candidate.message_id, now, record_attempt)

    def _conversation_allowed(self, candidate: ObservationCandidate, authorized: bool) -> bool:
        chat_id = candidate.group_key.chat_id
        settings = self._conversation_active
        return (
            authorized is True and settings is not None and settings.enabled
            and chat_id in self._config.group_allowlist
            and chat_id in settings.reply_transfer_group_allowlist and chat_id in settings.group_allowlist
        )

    def begin_conversation(
        self, candidate: ObservationCandidate, *, active: bool, authorized: bool,
    ) -> ConversationAdmission | None:
        if type(candidate) is not ObservationCandidate or candidate.candidate_type != "general_conversation":
            return None
        return self._begin_conversation(candidate, active=active, authorized=authorized)

    def begin_continuation(
        self, candidate: ContinuationCandidate, *, active: bool, authorized: bool,
    ) -> ConversationAdmission | None:
        if (
            type(candidate) is not ContinuationCandidate or candidate.candidate_type != "conversation_continuation"
            or candidate.message_count != 1 or not self._continuation_allowed(candidate.group_key)
        ):
            return None
        return self._begin_conversation(candidate, active=active, authorized=authorized)

    def _continuation_allowed(self, key: GroupKey) -> bool:
        return self._continuation is not None and self._continuation.allows(key)

    def _begin_conversation(
        self, candidate: ObservationCandidate, *, active: bool, authorized: bool,
    ) -> ConversationAdmission | None:
        if (
            active is not True or type(candidate.group_key) is not GroupKey
            or not _valid_key(candidate.group_key) or type(candidate.candidate_id) is not str
            or not 1 <= len(candidate.candidate_id) <= 64
            or not 1 <= candidate.message_count <= MAX_TARGETS
            or type(candidate.context_revision) is not int or candidate.context_revision <= 0
            or type(candidate.created_at) not in (int, float)
            or not self._conversation_allowed(candidate, authorized)
        ):
            return None
        now = self._clock()
        if not 0 <= now - candidate.created_at < min(
            self._decision_ttl, CONVERSATION_DECISION_TTL, self._config.max_age_seconds, CONVERSATION_MAX_AGE,
        ):
            return None
        return ConversationAdmission(self._conversation_owner, candidate, now)

    def evaluate_conversation(
        self, admission: ConversationAdmission | None, decision: ConversationDecision | None, *,
        trigger_labels: frozenset[str], decided_at: float, active: bool, authorized: bool,
        explicit_conflict: bool = False, social_conflict: bool = False, record_attempt: bool = False,
        before_attempt: Callable[[], bool] | None = None,
        soft_budget: SendBudget | None = None,
    ) -> ActionGateResult:
        """Authorize a decision tied to this active job, using the shared send budget."""
        if active is not True:
            return ActionGateResult("disabled")
        if type(admission) is not ConversationAdmission or admission._owner is not self._conversation_owner:
            return ActionGateResult("invalid_candidate")
        candidate = admission._candidate
        continuation = isinstance(candidate, ContinuationCandidate)
        if not self._conversation_allowed(candidate, authorized) or (
            continuation and not self._continuation_allowed(candidate.group_key)
        ):
            return ActionGateResult("unauthorized")
        if (
            type(decision) is not ConversationDecision or decision.action is not DecisionAction.RESPOND
            or decision.candidate_type != candidate.candidate_type
            or type(trigger_labels) is not frozenset
            or not trigger_labels.issuperset(decision.target_message_ids)
        ):
            return ActionGateResult("invalid_decision")
        if explicit_conflict:
            return ActionGateResult("blocked_by_explicit_task")
        if social_conflict:
            return ActionGateResult("busy")

        with self._lock:
            now = self._clock()
            if (
                type(decided_at) not in (int, float) or not admission._issued_at <= decided_at <= now
                or decided_at - candidate.created_at >= min(self._decision_ttl, CONVERSATION_DECISION_TTL)
                or now - candidate.created_at >= min(self._config.max_age_seconds, CONVERSATION_MAX_AGE)
            ):
                return ActionGateResult("expired")
            if (admission._decision is not None or record_attempt) and admission._decision is not decision:
                return ActionGateResult("invalid_decision")
            cooldown = self._continuation.cooldown_seconds if continuation and self._continuation else None
            soft_cooldown = None if soft_budget is None else (
                soft_budget.continuation_cooldown_seconds if continuation else soft_budget.ordinary_cooldown_seconds
            )
            result = self._account_attempt(
                candidate.group_key, candidate.candidate_id, now, record_attempt, cooldown=cooldown,
                before_attempt=before_attempt, soft_budget=soft_budget, soft_cooldown=soft_cooldown,
            )
            if result.allowed:
                admission._decision = decision
            return result

    def _account_attempt(
        self, key: GroupKey, identity: int | str, now: float, record_attempt: bool, *, cooldown: float | None = None,
        before_attempt: Callable[[], bool] | None = None, soft_budget: SendBudget | None = None,
        soft_cooldown: float | None = None,
    ) -> ActionGateResult:
        self._prune(now)
        config = self._config
        groups = {attempt.key for attempt in self._attempts}
        history = [attempt for attempt in self._attempts if attempt.key == key]
        cooldown = config.cooldown_seconds if cooldown is None else cooldown
        remaining = max(0.0, history[-1].at + cooldown - now) if history else 0.0
        budget = ActionGateResult("accepted", remaining, len(history), len(self._attempts), len(groups))
        if any(attempt.identity == identity for attempt in history):
            return replace(budget, reason="duplicate")
        if remaining > 0:
            return replace(budget, reason="cooldown")
        if budget.group_used >= config.max_per_group_hour:
            return replace(budget, reason="group_rate_limited")
        if budget.global_used >= config.max_global_hour:
            return replace(budget, reason="global_rate_limited")
        if not history and budget.tracked_groups >= self._max_tracked_groups:
            return replace(budget, reason="capacity_exceeded")
        if soft_budget is not None:
            if soft_cooldown is not None and history and (remaining := history[-1].at + soft_cooldown - now) > 0:
                return replace(budget, reason="cooldown", cooldown_remaining=remaining, soft_limited=True)
            if (reason := soft_budget.attempts.rejection(budget.group_used, budget.global_used)) is not None:
                return replace(budget, reason=reason, soft_limited=True)
        if not record_attempt:
            return budget
        if before_attempt is not None and not before_attempt():
            return replace(budget, reason="invalid_candidate")
        self._attempts.append(_Attempt(now, key, identity))
        return ActionGateResult(
            "accepted", cooldown, budget.group_used + 1, budget.global_used + 1,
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
