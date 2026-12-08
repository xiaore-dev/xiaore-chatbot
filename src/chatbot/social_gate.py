from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from threading import Lock
from time import monotonic
from typing import Literal

from .group_context import GroupKey
from .perception import (
    NormalizedMessage,
    SocialConfigurationError,
    read_social_allowlist,
    read_social_flag,
    read_social_number,
)


_HOUR = 3600
_MAX_ID = 2**63 - 1
_MIN_ID = -(2**63)
_BODY_EDGES = " \t\r\n,，。.!！?？、:：…~～吗呀啊哦呢吧"
_FILLERS = frozenset({"有人", "有人在", "随便", "无聊", "你好", "早安", "晚安", "再见"})

type CandidateRule = Literal["open_knowledge", "open_help", "open_skill"]
type GateReason = Literal[
    "disabled", "unauthorized", "invalid_message", "explicit_task", "pending_task", "agent_busy",
    "not_candidate", "duplicate", "cooldown", "group_rate_limited", "global_rate_limited",
    "capacity_exceeded", "accepted",
]

_OPEN_RULES: tuple[tuple[CandidateRule, tuple[str, ...]], ...] = (
    ("open_knowledge", ("有没有人知道", "有人知道", "有谁知道")),
    ("open_help", ("谁能帮我", "有谁能帮我", "有没有人能帮我")),
    ("open_skill", ("有人会", "有没有人会")),
)


@dataclass(frozen=True, slots=True)
class SocialGateConfig:
    enabled: bool = False
    group_allowlist: frozenset[int] = frozenset()
    cooldown_seconds: float = 30.0
    max_per_group_hour: int = 10
    max_global_hour: int = 60
    max_tracked_groups: int = 64

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise SocialConfigurationError("SOCIAL_GATE_ENABLED 必须是布尔值")
        if not isinstance(self.group_allowlist, frozenset) or any(
            type(group_id) is not int or not 0 < group_id <= _MAX_ID for group_id in self.group_allowlist
        ):
            raise SocialConfigurationError("SOCIAL_GATE_GROUP_ALLOWLIST 必须包含有效群号")
        if type(self.cooldown_seconds) not in (int, float) or not 0 < self.cooldown_seconds <= _HOUR:
            raise SocialConfigurationError("SOCIAL_GATE_COOLDOWN_SECONDS 必须大于 0 且不超过 3600 秒")
        for name, value, maximum in (
            ("MAX_PER_GROUP_HOUR", self.max_per_group_hour, 1000),
            ("MAX_GLOBAL_HOUR", self.max_global_hour, 10000),
            ("MAX_TRACKED_GROUPS", self.max_tracked_groups, 256),
        ):
            if type(value) is not int or not 1 <= value <= maximum:
                raise SocialConfigurationError(f"SOCIAL_GATE_{name} 必须是 1 到 {maximum} 的整数")

    @classmethod
    def from_settings(cls, settings: Mapping[str, str | None]) -> "SocialGateConfig":
        defaults = cls()
        return cls(
            enabled=read_social_flag(settings, "SOCIAL_GATE_ENABLED"),
            group_allowlist=read_social_allowlist(settings, "SOCIAL_GATE_GROUP_ALLOWLIST"),
            cooldown_seconds=read_social_number(
                settings, "SOCIAL_GATE_COOLDOWN_SECONDS", defaults.cooldown_seconds, float,
            ),
            max_per_group_hour=read_social_number(
                settings, "SOCIAL_GATE_MAX_PER_GROUP_HOUR", defaults.max_per_group_hour, int,
            ),
            max_global_hour=read_social_number(settings, "SOCIAL_GATE_MAX_GLOBAL_HOUR", defaults.max_global_hour, int),
            max_tracked_groups=read_social_number(
                settings, "SOCIAL_GATE_MAX_TRACKED_GROUPS", defaults.max_tracked_groups, int,
            ),
        )


@dataclass(frozen=True, slots=True)
class SocialCandidate:
    key: GroupKey = field(repr=False)
    message_id: int = field(repr=False)
    rule: CandidateRule
    context_revision: int
    created_at: float


@dataclass(frozen=True, slots=True)
class GateDecision:
    reason: GateReason
    rule: CandidateRule | None = None
    cooldown_remaining: float = 0.0
    group_used: int = 0
    global_used: int = 0
    tracked_groups: int = 0
    candidate: SocialCandidate | None = None

    @property
    def accepted(self) -> bool:
        return self.candidate is not None


class CandidatePolicy:
    """Match a small set of open requests in standalone text messages."""

    @staticmethod
    def match(message: NormalizedMessage) -> CandidateRule | None:
        if not message.segment_types or any(kind != "text" for kind in message.segment_types):
            return None
        text = message.text.strip()
        if "@" in text or "＠" in text or "[cq:" in text.casefold():
            return None
        for rule, prefixes in _OPEN_RULES:
            if rule == "open_skill" and not text.rstrip("?？").rstrip().endswith("吗"):
                continue
            for prefix in prefixes:
                if text.startswith(prefix):
                    if prefix == "有人知道" and not text.endswith(("吗", "?", "？")):
                        return None
                    body = text[len(prefix):].strip(_BODY_EDGES)
                    distinct_chars = {character for character in body if character.isalnum()}
                    if body not in _FILLERS and len(distinct_chars) >= 2:
                        return rule
        return None


def _valid_message(message: NormalizedMessage, context_revision: int) -> bool:
    return (
        type(message) is NormalizedMessage and message.chat_type == "group"
        and type(message.platform) is str and 0 < len(message.platform) <= 32
        and type(message.bot_id) is str and 0 < len(message.bot_id) <= 64
        and type(message.chat_id) is int and 0 < message.chat_id <= _MAX_ID
        and type(message.sender_id) is int and 0 < message.sender_id <= _MAX_ID
        and str(message.sender_id) != message.bot_id
        and type(message.message_id) is int and _MIN_ID <= message.message_id <= _MAX_ID
        and type(message.text) is str and len(message.text) <= 20000
        and type(message.mentions) is tuple and type(message.segment_types) is tuple
        and type(context_revision) is int and context_revision > 0
    )


class SocialGate:
    """Admit local candidates and keep only bounded, rolling quota records."""

    def __init__(self, config: SocialGateConfig, *, clock: Callable[[], float] = monotonic) -> None:
        self._config = config
        self._clock = clock
        self._lock = Lock()
        self._groups: dict[GroupKey, dict[int, float]] = {}
        self._admissions: deque[tuple[float, GroupKey, int]] = deque()

    def evaluate(
        self, message: NormalizedMessage, *, locally_authorized: bool, context_revision: int,
        pending_task: bool = False, agent_busy: bool = False,
    ) -> GateDecision:
        config = self._config
        if not config.enabled:
            return GateDecision("disabled")
        if not _valid_message(message, context_revision):
            return GateDecision("invalid_message")
        if locally_authorized is not True or message.chat_id not in config.group_allowlist:
            return GateDecision("unauthorized")
        if (
            message.mentions or message.reply_to is not None or "at" in message.segment_types
            or "reply" in message.segment_types or message.text.lstrip().startswith("/")
        ):
            return GateDecision("explicit_task")

        rule = CandidatePolicy.match(message)
        key = GroupKey(message.platform, message.bot_id, message.chat_id)
        with self._lock:
            now = self._clock()
            self._prune(now)
            history = self._groups.get(key)
            remaining = 0.0
            group_used = 0
            if history is not None:
                last_at = next(reversed(history.values()))
                remaining = max(0.0, last_at + config.cooldown_seconds - now)
                group_used = len(history)
            decision = GateDecision(
                "not_candidate", rule, remaining, group_used, len(self._admissions), len(self._groups),
            )
            if history is not None and message.message_id in history:
                return replace(decision, reason="duplicate")
            if pending_task:
                return replace(decision, reason="pending_task")
            if agent_busy:
                return replace(decision, reason="agent_busy")
            if rule is None:
                return decision
            if remaining > 0:
                return replace(decision, reason="cooldown")
            if decision.group_used >= config.max_per_group_hour:
                return replace(decision, reason="group_rate_limited")
            if decision.global_used >= config.max_global_hour:
                return replace(decision, reason="global_rate_limited")
            if history is None:
                if decision.tracked_groups >= config.max_tracked_groups:
                    return replace(decision, reason="capacity_exceeded")
                history = self._groups[key] = {}

            history[message.message_id] = now
            self._admissions.append((now, key, message.message_id))
            return GateDecision(
                "accepted", rule, config.cooldown_seconds, len(history), len(self._admissions), len(self._groups),
                SocialCandidate(key, message.message_id, rule, context_revision, now),
            )

    def prune(self) -> None:
        with self._lock:
            self._prune(self._clock())

    def clear(self) -> None:
        with self._lock:
            self._admissions.clear()
            self._groups.clear()

    def _prune(self, now: float) -> None:
        while self._admissions and now - self._admissions[0][0] >= _HOUR:
            _, key, message_id = self._admissions.popleft()
            history = self._groups[key]
            del history[message_id]
            if not history:
                del self._groups[key]
