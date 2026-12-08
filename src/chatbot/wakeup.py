from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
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


_MIN_ID = -(2**63)
_MAX_ID = 2**63 - 1
_DEFAULT_TTL = 600.0
_DEFAULT_MAX_ENTRIES = 4096
MAX_BOT_REPLY_CHARS = 500

type BotMessageSource = Literal["agent", "wakeup"]
type WakeupSource = Literal["mention", "reply_to_bot", "none"]
type BotMessageEventKind = Literal["registered", "duplicate", "collision", "expired", "evicted", "cleared"]
type _BotMessageIdentity = tuple[GroupKey, int]


def _validate_registry_bounds(ttl: float, max_entries: int) -> None:
    if type(ttl) not in (int, float) or not 0 < ttl <= 86400:
        raise SocialConfigurationError("SOCIAL_BOT_MESSAGE_TTL 必须是大于 0 且不超过 86400 的秒数")
    if type(max_entries) is not int or not 1 <= max_entries <= 65536:
        raise SocialConfigurationError("SOCIAL_BOT_MESSAGE_MAX_ENTRIES 必须是 1 到 65536 的整数")


@dataclass(frozen=True, slots=True)
class WakeupConfig:
    enabled: bool = False
    mention: bool = True
    reply: bool = True
    max_context_messages: int = 20
    max_context_chars: int = 8000
    bot_message_ttl: float = _DEFAULT_TTL
    bot_message_max_entries: int = _DEFAULT_MAX_ENTRIES
    transfer_group_allowlist: frozenset[int] = frozenset()

    def __post_init__(self) -> None:
        for value, name in (
            (self.enabled, "SOCIAL_WAKEUP_ENABLED"),
            (self.mention, "SOCIAL_WAKEUP_MENTION"),
            (self.reply, "SOCIAL_WAKEUP_REPLY"),
        ):
            if type(value) is not bool:
                raise SocialConfigurationError(f"{name} 必须是布尔值")
        if type(self.max_context_messages) is not int or not 1 <= self.max_context_messages <= 100:
            raise SocialConfigurationError("SOCIAL_WAKEUP_MAX_CONTEXT_MESSAGES 必须是 1 到 100 的整数")
        if type(self.max_context_chars) is not int or not 1 <= self.max_context_chars <= 20000:
            raise SocialConfigurationError("SOCIAL_WAKEUP_MAX_CONTEXT_CHARS 必须是 1 到 20000 的整数")
        if not isinstance(self.transfer_group_allowlist, frozenset) or any(
            type(group_id) is not int or not 0 < group_id <= _MAX_ID for group_id in self.transfer_group_allowlist
        ):
            raise SocialConfigurationError("SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST 必须包含有效群号")
        _validate_registry_bounds(self.bot_message_ttl, self.bot_message_max_entries)

    @classmethod
    def from_settings(cls, settings: Mapping[str, str | None]) -> "WakeupConfig":
        defaults = cls()

        def flag(name: str, default: bool) -> bool:
            return default if settings.get(name) is None else read_social_flag(settings, name)

        return cls(
            enabled=flag("SOCIAL_WAKEUP_ENABLED", defaults.enabled),
            mention=flag("SOCIAL_WAKEUP_MENTION", defaults.mention),
            reply=flag("SOCIAL_WAKEUP_REPLY", defaults.reply),
            max_context_messages=read_social_number(
                settings, "SOCIAL_WAKEUP_MAX_CONTEXT_MESSAGES", defaults.max_context_messages, int,
            ),
            max_context_chars=read_social_number(
                settings, "SOCIAL_WAKEUP_MAX_CONTEXT_CHARS", defaults.max_context_chars, int,
            ),
            bot_message_ttl=read_social_number(settings, "SOCIAL_BOT_MESSAGE_TTL", defaults.bot_message_ttl, float),
            bot_message_max_entries=read_social_number(
                settings, "SOCIAL_BOT_MESSAGE_MAX_ENTRIES", defaults.bot_message_max_entries, int,
            ),
            transfer_group_allowlist=read_social_allowlist(settings, "SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST"),
        )


@dataclass(frozen=True, slots=True)
class RegisteredBotMessage:
    key: GroupKey = field(repr=False)
    message_id: int = field(repr=False)
    source: BotMessageSource
    received_at: float
    text: str = field(repr=False)
    turn_id: str


@dataclass(frozen=True, slots=True)
class BotMessageEvent:
    kind: BotMessageEventKind
    key: GroupKey = field(repr=False)
    cache_size: int
    turn_id: str | None = None


@dataclass(frozen=True, slots=True)
class _RegistryEntry:
    received_at: float
    message: RegisteredBotMessage | None = field(repr=False)


def _valid_identity(key: GroupKey, message_id: int) -> bool:
    return (
        type(key) is GroupKey
        and type(key.platform) is str and 1 <= len(key.platform) <= 32
        and type(key.bot_id) is str and 1 <= len(key.bot_id) <= 64
        and type(key.chat_id) is int and 0 < key.chat_id <= _MAX_ID
        and type(message_id) is int and _MIN_ID <= message_id <= _MAX_ID
    )


class BotMessageRegistry:
    """Bounded reference index for replies confirmed by the transport caller."""

    def __init__(
        self,
        *,
        ttl: float = _DEFAULT_TTL,
        max_entries: int = _DEFAULT_MAX_ENTRIES,
        clock: Callable[[], float] = monotonic,
        on_event: Callable[[BotMessageEvent], None] | None = None,
    ) -> None:
        _validate_registry_bounds(ttl, max_entries)
        self._ttl = ttl
        self._max_entries = max_entries
        self._clock = clock
        self._on_event = on_event
        self._records: OrderedDict[_BotMessageIdentity, _RegistryEntry] = OrderedDict()

    def register(
        self,
        key: GroupKey,
        message_id: int,
        *,
        source: BotMessageSource,
        text: str,
        turn_id: str,
    ) -> bool:
        if (
            not _valid_identity(key, message_id)
            or source not in ("agent", "wakeup")
            or type(text) is not str or not text[:MAX_BOT_REPLY_CHARS].strip()
            or type(turn_id) is not str or not 1 <= len(turn_id) <= 64
        ):
            return False

        now = self._clock()
        self._prune(now)
        identity = key, message_id
        clipped = text[:MAX_BOT_REPLY_CHARS]
        if entry := self._records.get(identity):
            original = entry.message
            if original is not None and (original.turn_id, original.source, original.text) == (turn_id, source, clipped):
                self._report("duplicate", key, turn_id)
                return False
            # The ID no longer identifies a unique confirmed reply within the live window.
            self._records[identity] = _RegistryEntry(now, None)
            self._records.move_to_end(identity)
            self._report("collision", key, turn_id)
            return False

        if len(self._records) == self._max_entries:
            (old_key, _), old_entry = self._records.popitem(last=False)
            self._report("evicted", old_key, self._turn_id(old_entry))
        message = RegisteredBotMessage(key, message_id, source, now, clipped, turn_id)
        self._records[identity] = _RegistryEntry(now, message)
        self._report("registered", key, turn_id)
        return True

    def lookup(self, key: GroupKey, message_id: int) -> RegisteredBotMessage | None:
        if not _valid_identity(key, message_id):
            return None
        self.prune()
        entry = self._records.get((key, message_id))
        return entry.message if entry is not None else None

    def prune(self) -> None:
        self._prune(self._clock())

    def clear(self) -> None:
        while self._records:
            (key, _), entry = self._records.popitem(last=False)
            self._report("cleared", key, self._turn_id(entry))

    def __len__(self) -> int:
        self.prune()
        return len(self._records)

    def _prune(self, now: float) -> None:
        while self._records and now - next(iter(self._records.values())).received_at >= self._ttl:
            (key, _), entry = self._records.popitem(last=False)
            self._report("expired", key, self._turn_id(entry))

    @staticmethod
    def _turn_id(entry: _RegistryEntry) -> str | None:
        return entry.message.turn_id if entry.message is not None else None

    def _report(self, kind: BotMessageEventKind, key: GroupKey, turn_id: str | None) -> None:
        if self._on_event is not None:
            self._on_event(BotMessageEvent(kind, key, len(self._records), turn_id))


@dataclass(frozen=True, slots=True)
class WakeupDecision:
    source: WakeupSource
    reason: str
    reference: RegisteredBotMessage | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class WakeupPolicy:
    mention: bool = True
    reply: bool = True

    def evaluate(self, message: NormalizedMessage, registry: BotMessageRegistry) -> WakeupDecision:
        if message.chat_type != "group":
            return WakeupDecision("none", "not_group")
        if str(message.sender_id) == message.bot_id:
            return WakeupDecision("none", "self_message")

        mentioned = message.bot_id != "all" and message.bot_id in message.mentions
        reference = None
        if self.reply and message.reply_to is not None and message.reply_to != message.message_id:
            key = GroupKey(message.platform, message.bot_id, message.chat_id)
            reference = registry.lookup(key, message.reply_to)

        if self.mention and mentioned:
            return WakeupDecision("mention", "matched", reference)
        if reference is not None:
            return WakeupDecision("reply_to_bot", "matched", reference)
        if message.reply_to is not None:
            return WakeupDecision("none", "untrusted_reply" if self.reply else "reply_disabled")
        if mentioned:
            return WakeupDecision("none", "mention_disabled")
        return WakeupDecision("none", "no_trigger")
