from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from os import PathLike, environ as process_environ
from pathlib import Path
from time import monotonic
from typing import Literal

from dotenv.parser import parse_stream


_DEFAULT_DEDUP_TTL = 300.0
_DEFAULT_DEDUP_MAX_ENTRIES = 4096
_MAX_QQ_ID = 2**63 - 1


@dataclass(frozen=True, slots=True, weakref_slot=True)
class NormalizedMessage:
    """A platform-neutral snapshot of one incoming message."""

    platform: str
    bot_id: str
    chat_type: Literal["private", "group"]
    chat_id: int
    sender_id: int
    message_id: int
    text: str = field(repr=False)
    mentions: tuple[str, ...] = field(repr=False)
    reply_to: int | None
    segment_types: tuple[str, ...]
    timestamp: int


class SocialConfigurationError(ValueError):
    """An invalid setting whose value must stay out of diagnostics."""


def _validate_dedup(ttl: float, max_entries: int) -> None:
    if type(ttl) not in {int, float} or not 0 < ttl <= 86400:
        raise SocialConfigurationError("SOCIAL_DEDUP_TTL 必须是大于 0 且不超过 86400 的秒数")
    if type(max_entries) is not int or not 1 <= max_entries <= 65536:
        raise SocialConfigurationError("SOCIAL_DEDUP_MAX_ENTRIES 必须是 1 到 65536 的整数")


def _read_env_file(path: str | PathLike[str]) -> dict[str, str | None]:
    try:
        with Path(path).open(encoding="utf-8") as stream:
            values: dict[str, str | None] = {}
            for binding in parse_stream(stream):
                if binding.error:
                    raise SocialConfigurationError("社交感知的 .env 配置文件语法无效")
                if binding.key is not None:
                    values[binding.key] = binding.value
            return values
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        pass
    raise SocialConfigurationError("无法读取社交感知的 .env 配置文件")


def load_social_settings(
    environ: Mapping[str, str] | None = None,
    *,
    env_file: str | PathLike[str] | None = ".env",
) -> dict[str, str | None]:
    """Load social stages from a consistent configuration snapshot."""
    file_values = _read_env_file(env_file) if env_file is not None else {}
    values = {name: value for name, value in file_values.items() if name.startswith("SOCIAL_")}
    if "SOCIAL_ENABLED" in values:
        return values
    inherited = process_environ if environ is None else environ
    context_from_file = "SOCIAL_CONTEXT_ENABLED" in values
    wakeup_from_file = "SOCIAL_WAKEUP_ENABLED" in values
    buffer_from_file = "SOCIAL_BUFFER_ENABLED" in values
    gate_from_file = "SOCIAL_GATE_ENABLED" in values
    observation_from_file = "SOCIAL_OBSERVATION_ENABLED" in values
    activity_from_file = "SOCIAL_ACTIVITY_ENABLED" in values
    timing_from_file = "SOCIAL_PARTICIPATION_TIMING_ENABLED" in values
    budget_from_file = "SOCIAL_PARTICIPATION_BUDGET_ENABLED" in values
    profiles_from_file = timing_from_file or budget_from_file or "SOCIAL_PARTICIPATION_TIMING_GROUP_PROFILES" in values
    conversation_from_file = "SOCIAL_CONVERSATION_DECISION_ENABLED" in values
    conversation_active_from_file = "SOCIAL_CONVERSATION_ACTIVE_ENABLED" in values
    continuation_from_file = "SOCIAL_CONVERSATION_CONTINUATION_ENABLED" in values
    decision_from_file = "SOCIAL_DECISION_MODE" in values
    active_from_file = decision_from_file or "SOCIAL_ACTIVE_GROUP_ALLOWLIST" in values
    values.update({
        name: value for name, value in inherited.items()
        if name.startswith("SOCIAL_") and not (context_from_file and name.startswith("SOCIAL_CONTEXT_"))
        and not (wakeup_from_file and name.startswith(("SOCIAL_WAKEUP_", "SOCIAL_BOT_MESSAGE_")))
        and not (buffer_from_file and name.startswith("SOCIAL_BUFFER_"))
        and not (gate_from_file and name.startswith("SOCIAL_GATE_"))
        and not (observation_from_file and name.startswith("SOCIAL_OBSERVATION_"))
        and not (activity_from_file and name.startswith("SOCIAL_ACTIVITY_"))
        and not (timing_from_file and name.startswith("SOCIAL_PARTICIPATION_TIMING_"))
        and not (budget_from_file and name.startswith("SOCIAL_PARTICIPATION_BUDGET_"))
        and not (profiles_from_file and name == "SOCIAL_PARTICIPATION_TIMING_GROUP_PROFILES")
        and not (conversation_from_file and name.startswith("SOCIAL_CONVERSATION_DECISION_"))
        and not (continuation_from_file and name.startswith("SOCIAL_CONVERSATION_CONTINUATION_"))
        and not (
            conversation_active_from_file
            and name.startswith(("SOCIAL_CONVERSATION_ACTIVE_", "SOCIAL_CONVERSATION_REPLY_"))
        )
        and not (decision_from_file and name.startswith("SOCIAL_DECISION_"))
        and not (active_from_file and name.startswith("SOCIAL_ACTIVE_"))
    })
    return values


def _setting(values: Mapping[str, str | None], name: str, default: str = "") -> str:
    value = values.get(name)
    if value is None:
        return default
    if type(value) is not str:
        raise SocialConfigurationError(f"{name} 必须是字符串")
    return value.strip()


def read_social_flag(values: Mapping[str, str | None], name: str) -> bool:
    value = _setting(values, name).lower()
    if value in {"true", "yes", "on", "1"}:
        return True
    if value in {"", "false", "no", "off", "0"}:
        return False
    raise SocialConfigurationError(f"{name} 必须是布尔值")


def read_social_allowlist(values: Mapping[str, str | None], name: str) -> frozenset[int]:
    value = _setting(values, name)
    if not value:
        return frozenset()

    groups = set()
    for part in value.split(","):
        token = part.strip()
        digits = token.lstrip("0")
        if (
            not token.isascii() or not token.isdecimal()
            or not 1 <= len(digits) <= 19 or int(digits) > _MAX_QQ_ID
        ):
            raise SocialConfigurationError(f"{name} 必须是用逗号分隔的有效群号")
        groups.add(int(digits))
    return frozenset(groups)


def read_social_number[Number: (int, float)](
    values: Mapping[str, str | None], name: str, default: Number, convert: type[Number],
) -> Number:
    value = _setting(values, name, str(default))
    try:
        return convert(value)
    except ValueError:
        pass
    expected = "整数" if convert is int else "数字"
    raise SocialConfigurationError(f"{name} 必须是{expected}")


@dataclass(frozen=True, slots=True)
class SocialConfig:
    enabled: bool = False
    group_allowlist: frozenset[int] = frozenset()
    max_message_chars: int = 2000
    dedup_ttl: float = _DEFAULT_DEDUP_TTL
    dedup_max_entries: int = _DEFAULT_DEDUP_MAX_ENTRIES

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise SocialConfigurationError("SOCIAL_ENABLED 必须是布尔值")
        if not isinstance(self.group_allowlist, frozenset) or any(
            type(group_id) is not int or not 1 <= group_id <= _MAX_QQ_ID
            for group_id in self.group_allowlist
        ):
            raise SocialConfigurationError("SOCIAL_GROUP_ALLOWLIST 必须包含有效群号")
        if type(self.max_message_chars) is not int or not 1 <= self.max_message_chars <= 20000:
            raise SocialConfigurationError("SOCIAL_MAX_MESSAGE_CHARS 必须是 1 到 20000 的整数")
        _validate_dedup(self.dedup_ttl, self.dedup_max_entries)

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        env_file: str | PathLike[str] | None = ".env",
    ) -> "SocialConfig":
        return cls.from_settings(load_social_settings(environ, env_file=env_file))

    @classmethod
    def from_settings(cls, values: Mapping[str, str | None]) -> "SocialConfig":
        defaults = cls()
        return cls(
            enabled=read_social_flag(values, "SOCIAL_ENABLED"),
            group_allowlist=read_social_allowlist(values, "SOCIAL_GROUP_ALLOWLIST"),
            max_message_chars=read_social_number(values, "SOCIAL_MAX_MESSAGE_CHARS", defaults.max_message_chars, int),
            dedup_ttl=read_social_number(values, "SOCIAL_DEDUP_TTL", defaults.dedup_ttl, float),
            dedup_max_entries=read_social_number(values, "SOCIAL_DEDUP_MAX_ENTRIES", defaults.dedup_max_entries, int),
        )


type _MessageIdentity = tuple[str, str, str, int, int]


class MessageDeduplicator:
    """Retain only bounded message keys, owned by a single event loop."""

    def __init__(
        self,
        *,
        ttl: float = _DEFAULT_DEDUP_TTL,
        max_entries: int = _DEFAULT_DEDUP_MAX_ENTRIES,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        _validate_dedup(ttl, max_entries)
        self._ttl = ttl
        self._max_entries = max_entries
        self._clock = clock
        self._seen: OrderedDict[_MessageIdentity, float] = OrderedDict()

    def accept(self, message: NormalizedMessage) -> bool:
        now = self._clock()
        self._expire(now)
        key = (message.platform, message.bot_id, message.chat_type, message.chat_id, message.message_id)
        if key in self._seen:
            return False

        if len(self._seen) == self._max_entries:
            self._seen.popitem(last=False)
        self._seen[key] = now
        return True

    def _expire(self, now: float) -> None:
        while self._seen and now - next(iter(self._seen.values())) >= self._ttl:
            self._seen.popitem(last=False)

    def __len__(self) -> int:
        self._expire(self._clock())
        return len(self._seen)
