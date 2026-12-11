from collections.abc import Mapping
from dataclasses import dataclass, field

from .perception import (
    SocialConfigurationError,
    read_social_allowlist,
    read_social_flag,
    read_social_number,
)


_ADDRESS_ALIASES_KEY = "SOCIAL_OBSERVATION_ADDRESS_ALIASES"
_MAX_ADDRESS_ALIASES = 8
_ADDRESS_SEPARATORS = " \t\r\n,，、:：.。!?！？~～"
_ADDRESS_LEADS = ("我想让", "我想请", "我想问", "我要", "请问", "麻烦", "问一下", "问问", "想让", "请", "让")
_ADDRESS_REQUESTS = ("回答", "回复", "解答", "解释", "帮", "看看", "说说", "讲讲", "能不能", "可不可以")
_DIRECT_ADDRESS_STARTS = ("你", "在吗", "在不在", "有空吗", "我想问", *_ADDRESS_REQUESTS)


@dataclass(frozen=True, slots=True)
class ObservationConfig:
    """Settings for local observation of ordinary group conversations."""

    enabled: bool = False
    group_allowlist: frozenset[int] = field(default=frozenset(), repr=False)
    quiet_seconds: float = 1.5
    max_wait_seconds: float = 5.0
    min_messages: int = 3
    max_messages: int = 12
    cooldown_seconds: float = 15.0
    max_per_group_hour: int = 10
    max_global_hour: int = 60
    max_pending_groups: int = 64
    state_ttl: float = 600.0
    max_tracked_groups: int = 64
    address_aliases: frozenset[str] = field(default=frozenset(), repr=False)

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise SocialConfigurationError("SOCIAL_OBSERVATION_ENABLED 必须是布尔值")
        if (
            not isinstance(self.group_allowlist, frozenset)
            or len(self.group_allowlist) > 256
            or any(type(group) is not int or not 0 < group < 2**63 for group in self.group_allowlist)
        ):
            raise SocialConfigurationError("SOCIAL_OBSERVATION_GROUP_ALLOWLIST 必须包含至多 256 个有效群号")
        if (
            not isinstance(self.address_aliases, frozenset) or len(self.address_aliases) > _MAX_ADDRESS_ALIASES
            or any(
                type(alias) is not str or not 1 <= len(alias) <= 32 or alias.strip() != alias
                or not any(char.isalnum() for char in alias)
                or any(not (char.isalnum() or char in " _-") for char in alias)
                for alias in self.address_aliases
            )
        ):
            raise SocialConfigurationError(f"{_ADDRESS_ALIASES_KEY} 必须包含至多 8 个有效昵称，每个最多 32 字符")
        for name, value, maximum in (
            ("QUIET_SECONDS", self.quiet_seconds, 60),
            ("MAX_WAIT_SECONDS", self.max_wait_seconds, 60),
            ("COOLDOWN_SECONDS", self.cooldown_seconds, 3600),
            ("STATE_TTL", self.state_ttl, 86400),
        ):
            if type(value) not in (int, float) or not 0 < value <= maximum:
                raise SocialConfigurationError(f"SOCIAL_OBSERVATION_{name} 必须大于 0 且不超过 {maximum} 秒")
        for name, value, maximum in (
            ("MIN_MESSAGES", self.min_messages, 64),
            ("MAX_MESSAGES", self.max_messages, 64),
            ("MAX_PER_GROUP_HOUR", self.max_per_group_hour, 1000),
            ("MAX_GLOBAL_HOUR", self.max_global_hour, 10000),
            ("MAX_PENDING_GROUPS", self.max_pending_groups, 256),
            ("MAX_TRACKED_GROUPS", self.max_tracked_groups, 256),
        ):
            if type(value) is not int or not 1 <= value <= maximum:
                raise SocialConfigurationError(f"SOCIAL_OBSERVATION_{name} 必须是 1 到 {maximum} 的整数")
        if self.min_messages > self.max_messages:
            raise SocialConfigurationError(
                "SOCIAL_OBSERVATION_MIN_MESSAGES 不能超过 SOCIAL_OBSERVATION_MAX_MESSAGES"
            )
        if self.quiet_seconds > self.max_wait_seconds:
            raise SocialConfigurationError(
                "SOCIAL_OBSERVATION_QUIET_SECONDS 不能超过 SOCIAL_OBSERVATION_MAX_WAIT_SECONDS"
            )

    def matches_direct_address(self, text: str) -> bool:
        if not self.address_aliases:
            return False
        text = text.strip().casefold()
        if len(text) >= 2 and text[0] in "-*•" and text[1] in " \t":
            text = text[2:].lstrip(" \t")
        for lead in ("", *_ADDRESS_LEADS):
            if not text.startswith(lead):
                continue
            address = text[len(lead):].lstrip()
            if address.startswith(("@", "＠")):
                address = address[1:].lstrip()
            for alias in self.address_aliases:
                name = alias.casefold()
                if not address.startswith(name):
                    continue
                suffix = address[len(name):]
                body = suffix.lstrip(_ADDRESS_SEPARATORS)
                if body.startswith(("/", "／")):
                    continue
                if lead:
                    if body.startswith(_ADDRESS_REQUESTS):
                        return True
                elif not suffix or suffix[0] in _ADDRESS_SEPARATORS or suffix.startswith(_DIRECT_ADDRESS_STARTS):
                    return True
        return False

    @classmethod
    def from_settings(cls, values: Mapping[str, str | None]) -> "ObservationConfig":
        defaults = cls()
        raw_aliases = values.get(_ADDRESS_ALIASES_KEY)
        if raw_aliases is not None and type(raw_aliases) is not str:
            raise SocialConfigurationError(f"{_ADDRESS_ALIASES_KEY} 必须是字符串")
        aliases = [alias.strip() for alias in raw_aliases.split(",", _MAX_ADDRESS_ALIASES)] if (
            raw_aliases and raw_aliases.strip()
        ) else []
        if len(aliases) > _MAX_ADDRESS_ALIASES or any(not alias for alias in aliases):
            raise SocialConfigurationError(f"{_ADDRESS_ALIASES_KEY} 必须用逗号分隔，最多可配置 8 个昵称")

        def number[N: (float, int)](name: str, default: N, convert: type[N]) -> N:
            return read_social_number(values, f"SOCIAL_OBSERVATION_{name}", default, convert)

        return cls(
            enabled=read_social_flag(values, "SOCIAL_OBSERVATION_ENABLED"),
            group_allowlist=read_social_allowlist(values, "SOCIAL_OBSERVATION_GROUP_ALLOWLIST"),
            quiet_seconds=number("QUIET_SECONDS", defaults.quiet_seconds, float),
            max_wait_seconds=number("MAX_WAIT_SECONDS", defaults.max_wait_seconds, float),
            min_messages=number("MIN_MESSAGES", defaults.min_messages, int),
            max_messages=number("MAX_MESSAGES", defaults.max_messages, int),
            cooldown_seconds=number("COOLDOWN_SECONDS", defaults.cooldown_seconds, float),
            max_per_group_hour=number("MAX_PER_GROUP_HOUR", defaults.max_per_group_hour, int),
            max_global_hour=number("MAX_GLOBAL_HOUR", defaults.max_global_hour, int),
            max_pending_groups=number("MAX_PENDING_GROUPS", defaults.max_pending_groups, int),
            state_ttl=number("STATE_TTL", defaults.state_ttl, float),
            max_tracked_groups=number("MAX_TRACKED_GROUPS", defaults.max_tracked_groups, int),
            address_aliases=frozenset(aliases),
        )


@dataclass(frozen=True, slots=True)
class ObservationTiming:
    min_messages: int
    max_messages: int
    quiet_seconds: float
    max_wait_seconds: float
    cooldown_seconds: float
    max_pending_groups: int
    max_tracked_groups: int
    state_ttl: float

    @classmethod
    def from_config(cls, config: ObservationConfig) -> "ObservationTiming":
        return cls(
            config.min_messages, config.max_messages, config.quiet_seconds, config.max_wait_seconds,
            config.cooldown_seconds, config.max_pending_groups, config.max_tracked_groups, config.state_ttl,
        )

    def within(self, config: ObservationConfig) -> bool:
        return (
            type(self.min_messages) is int and config.min_messages <= self.min_messages <= config.max_messages
            and 0 < self.quiet_seconds <= min(self.max_wait_seconds, config.quiet_seconds)
            and self.max_wait_seconds <= config.max_wait_seconds
            and config.cooldown_seconds <= self.cooldown_seconds <= 3600
            and self.max_messages == config.max_messages
            and self.max_pending_groups == config.max_pending_groups
            and self.max_tracked_groups == config.max_tracked_groups
            and self.state_ttl == config.state_ttl
        )


@dataclass(frozen=True, slots=True)
class ObservationPlan:
    timing: ObservationTiming
    profile: str | None
    activity_level: str | None
    reason: str
    adaptive: bool = False
