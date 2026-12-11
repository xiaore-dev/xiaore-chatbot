import json
from collections import OrderedDict
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from time import monotonic
from typing import TYPE_CHECKING, Literal

from .perception import (
    NormalizedMessage,
    SocialConfigurationError,
    read_social_flag,
    read_social_number,
)

if TYPE_CHECKING:
    from .context_journal import ContextChangeJournal


_MAX_ID = 2**63 - 1
_MIN_ID = -(2**63)
_MAX_RECORD_CHARS = 20000
_MAX_MENTIONS = 64
_MAX_SEGMENT_TYPES = 128
_LINE_SEPARATORS = str.maketrans({"\x85": r"\u0085", "\u2028": r"\u2028", "\u2029": r"\u2029"})

type GroupContextEventKind = Literal[
    "created", "appended", "duplicate", "rejected", "expired", "evicted", "cleared",
]
type ReferenceState = Literal["none", "resolved", "unresolved"]


@dataclass(frozen=True, slots=True)
class GroupContextConfig:
    enabled: bool = False
    max_messages: int = 30
    max_chars: int = 12000
    message_ttl: float = 600.0
    max_groups: int = 64

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise SocialConfigurationError("SOCIAL_CONTEXT_ENABLED 必须是布尔值")
        if type(self.max_messages) is not int or not 1 <= self.max_messages <= 256:
            raise SocialConfigurationError("SOCIAL_CONTEXT_MAX_MESSAGES 必须是 1 到 256 的整数")
        if type(self.max_chars) is not int or not 1 <= self.max_chars <= 120000:
            raise SocialConfigurationError("SOCIAL_CONTEXT_MAX_CHARS 必须是 1 到 120000 的整数")
        if type(self.message_ttl) not in (int, float) or not 0 < self.message_ttl <= 86400:
            raise SocialConfigurationError("SOCIAL_CONTEXT_MESSAGE_TTL 必须是大于 0 且不超过 86400 的秒数")
        if type(self.max_groups) is not int or not 1 <= self.max_groups <= 256:
            raise SocialConfigurationError("SOCIAL_CONTEXT_MAX_GROUPS 必须是 1 到 256 的整数")

    @classmethod
    def from_settings(cls, settings: Mapping[str, str | None]) -> "GroupContextConfig":
        defaults = cls()
        return cls(
            enabled=read_social_flag(settings, "SOCIAL_CONTEXT_ENABLED"),
            max_messages=read_social_number(
                settings, "SOCIAL_CONTEXT_MAX_MESSAGES", defaults.max_messages, int,
            ),
            max_chars=read_social_number(settings, "SOCIAL_CONTEXT_MAX_CHARS", defaults.max_chars, int),
            message_ttl=read_social_number(
                settings, "SOCIAL_CONTEXT_MESSAGE_TTL", defaults.message_ttl, float,
            ),
            max_groups=read_social_number(settings, "SOCIAL_CONTEXT_MAX_GROUPS", defaults.max_groups, int),
        )


@dataclass(frozen=True, slots=True)
class GroupKey:
    platform: str
    bot_id: str
    chat_id: int


@dataclass(frozen=True, slots=True)
class GroupContextSnapshot:
    key: GroupKey
    messages: tuple[NormalizedMessage, ...] = field(repr=False)
    revision: int


@dataclass(frozen=True, slots=True)
class GroupContextMessage:
    message: NormalizedMessage = field(repr=False)
    reference: ReferenceState


@dataclass(frozen=True, slots=True)
class GroupContextEvent:
    kind: GroupContextEventKind
    key: GroupKey = field(repr=False)
    groups: int
    messages: int
    chars: int
    expired: int
    revision: int
    reference: ReferenceState


@dataclass(frozen=True, slots=True)
class _ReceivedMessage:
    message: NormalizedMessage = field(repr=False)
    received_at: float


@dataclass(slots=True)
class _GroupHistory:
    messages: OrderedDict[int, _ReceivedMessage] = field(default_factory=OrderedDict, repr=False)
    chars: int = 0
    revision: int = 0

    def discard_oldest(self) -> None:
        _, received = self.messages.popitem(last=False)
        self.chars -= len(received.message.text)


def _bounded_label(value: object, max_chars: int) -> bool:
    return type(value) is str and 1 <= len(value) <= max_chars


def _valid_key(key: GroupKey) -> bool:
    return (
        _bounded_label(key.platform, 32)
        and _bounded_label(key.bot_id, 64)
        and type(key.chat_id) is int and 0 < key.chat_id <= _MAX_ID
    )


def _bounded_labels(values: object, max_items: int, max_chars: int) -> bool:
    return (
        type(values) is tuple and len(values) <= max_items
        and all(_bounded_label(value, max_chars) for value in values)
    )


def _valid_message(message: NormalizedMessage, max_chars: int) -> bool:
    return (
        type(message.sender_id) is int and 0 < message.sender_id <= _MAX_ID
        and type(message.message_id) is int and _MIN_ID <= message.message_id <= _MAX_ID
        and type(message.timestamp) is int and _MIN_ID <= message.timestamp <= _MAX_ID
        and type(message.text) is str and len(message.text) <= min(max_chars, _MAX_RECORD_CHARS)
        and _bounded_labels(message.mentions, _MAX_MENTIONS, 64)
        and _bounded_labels(message.segment_types, _MAX_SEGMENT_TYPES, 32)
        and (
            message.reply_to is None
            or type(message.reply_to) is int and _MIN_ID <= message.reply_to <= _MAX_ID
        )
    )


def _reference(message: NormalizedMessage, message_ids: Collection[int]) -> ReferenceState:
    if message.reply_to is None:
        return "none"
    if message.reply_to != message.message_id and message.reply_to in message_ids:
        return "resolved"
    return "unresolved"


def build_group_context(snapshot: GroupContextSnapshot) -> tuple[GroupContextMessage, ...]:
    """Annotate window-local references without retaining or expanding their targets."""
    message_ids = {message.message_id for message in snapshot.messages}
    return tuple(
        GroupContextMessage(message, _reference(message, message_ids))
        for message in snapshot.messages
    )


def format_group_context(snapshot: GroupContextSnapshot, *, max_chars: int) -> str:
    """Represent the newest complete suffix as JSON lines of untrusted message data."""
    if type(max_chars) is not int or max_chars < 0:
        raise ValueError("max_chars must be a non-negative integer")
    lines = []
    for entry in reversed(build_group_context(snapshot)):
        message = entry.message
        line = json.dumps({
            "sender_id": message.sender_id,
            "message_id": message.message_id,
            "timestamp": message.timestamp,
            "text": message.text,
            "mentions": message.mentions,
            "reply_to": message.reply_to,
            "reference": entry.reference,
            "segment_types": message.segment_types,
        }, ensure_ascii=False, separators=(",", ":")).translate(_LINE_SEPARATORS)
        cost = len(line) + (1 if lines else 0)
        if cost > max_chars:
            break
        lines.append(line)
        max_chars -= cost
    return "\n".join(reversed(lines))


class GroupContextManager:
    """Keep bounded group histories in a single event loop using synchronous operations."""

    def __init__(
        self,
        config: GroupContextConfig,
        *,
        clock: Callable[[], float] = monotonic,
        on_event: Callable[[GroupContextEvent], None] | None = None,
        journal: "ContextChangeJournal | None" = None,
    ) -> None:
        self._config = config
        self._clock = clock
        self._on_event = on_event
        self._journal = journal
        self._groups: OrderedDict[GroupKey, _GroupHistory] = OrderedDict()
        self._revision = 0

    def append(self, message: NormalizedMessage) -> bool:
        if not self._config.enabled or type(message) is not NormalizedMessage or message.chat_type != "group":
            return False
        key = GroupKey(message.platform, message.bot_id, message.chat_id)
        if not _valid_key(key):
            return False
        now = self._clock()
        self._prune(now)
        history = self._groups.get(key)
        if not _valid_message(message, self._config.max_chars):
            self._report("rejected", key, history)
            return False

        if history is not None and message.message_id in history.messages:
            original = history.messages[message.message_id].message
            if self._journal is not None and original != message:
                self._record_change(key, "conflict")
            self._report("duplicate", key, history, reference=_reference(original, history.messages))
            return False

        if history is None:
            if len(self._groups) == self._config.max_groups:
                evicted, _ = self._groups.popitem(last=False)
                self._advance_revision()
                self._record_change(evicted, "evicted")
                self._report("evicted", evicted)
            history = _GroupHistory()
            self._groups[key] = history
            kind = "created"
        else:
            kind = "appended"

        history.messages[message.message_id] = _ReceivedMessage(message, now)
        history.chars += len(message.text)
        before_trim = len(history.messages)
        while len(history.messages) > self._config.max_messages or history.chars > self._config.max_chars:
            history.discard_oldest()
        history.revision = self._advance_revision()
        self._groups.move_to_end(key)
        journal_kind = "capacity" if len(history.messages) < before_trim else kind
        self._record_change(key, journal_kind, history)
        self._report(kind, key, history, reference=_reference(message, history.messages))
        return True

    def snapshot(self, key: GroupKey, *, touch: bool = True) -> GroupContextSnapshot | None:
        """Read live messages, optionally leaving the group's LRU position alone."""
        if not isinstance(key, GroupKey) or not _valid_key(key):
            return None
        history = self._groups.get(key)
        if history is None:
            return None
        self._expire(key, history, self._clock())
        if not history.messages:
            return None
        if touch:
            self._groups.move_to_end(key)
        return GroupContextSnapshot(
            key, tuple(entry.message for entry in history.messages.values()), history.revision,
        )

    def revision(self, key: GroupKey) -> int | None:
        """Read the retained revision without copying messages or changing LRU order."""
        history = self._groups.get(key)
        return history.revision if history is not None else None

    def prune(self) -> None:
        self._prune(self._clock())

    def observe_duplicate(self, message: NormalizedMessage) -> None:
        if self._journal is not None:
            try:
                self._journal.observe_duplicate(message, self._clock())
            except Exception:
                self._discard_journal()

    def clear(self, key: GroupKey | None = None) -> None:
        if key is not None and (not isinstance(key, GroupKey) or not _valid_key(key)):
            return
        keys = tuple(self._groups) if key is None else (key,)
        for group_key in keys:
            if self._groups.pop(group_key, None) is not None:
                self._advance_revision()
                self._record_change(group_key, "cleared")
                self._report("cleared", group_key)

    def _prune(self, now: float) -> None:
        for key, history in tuple(self._groups.items()):
            self._expire(key, history, now)

    def _expire(self, key: GroupKey, history: _GroupHistory, now: float) -> None:
        expired = 0
        while history.messages:
            oldest = next(iter(history.messages.values()))
            if now - oldest.received_at < self._config.message_ttl:
                break
            history.discard_oldest()
            expired += 1

        if not expired:
            return
        history.revision = self._advance_revision()
        if not history.messages:
            del self._groups[key]
        self._record_change(key, "expired", history)
        self._report("expired", key, history, expired=expired)

    def _record_change(self, key: GroupKey, kind: str, history: _GroupHistory | None = None) -> None:
        journal = self._journal
        if journal is None:
            return
        try:
            snapshot, expires_at = None, 0.0
            if history is not None and history.messages:
                snapshot = GroupContextSnapshot(
                    key, tuple(entry.message for entry in history.messages.values()), history.revision,
                )
                expires_at = next(iter(history.messages.values())).received_at + self._config.message_ttl
            journal.record(key, kind, snapshot, expires_at)
        except Exception:
            # An incomplete evidence trail cannot be used after a collector failure.
            self._discard_journal()

    def _discard_journal(self) -> None:
        journal, self._journal = self._journal, None
        if journal is not None:
            journal.clear()

    def _advance_revision(self) -> int:
        self._revision += 1
        return self._revision

    def _report(
        self,
        kind: GroupContextEventKind,
        key: GroupKey,
        history: _GroupHistory | None = None,
        *,
        expired: int = 0,
        reference: ReferenceState = "none",
    ) -> None:
        if self._on_event is not None:
            self._on_event(GroupContextEvent(
                kind=kind,
                key=key,
                groups=len(self._groups),
                messages=0 if history is None else len(history.messages),
                chars=0 if history is None else history.chars,
                expired=expired,
                revision=self._revision if history is None else history.revision,
                reference=reference,
            ))
