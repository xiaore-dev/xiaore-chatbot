from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from time import monotonic
from typing import Literal
from uuid import uuid4

from .group_context import GroupKey
from .perception import NormalizedMessage, SocialConfigurationError, read_social_flag, read_social_number
from .wakeup import RegisteredBotMessage


_EMPTY_MENTION_SEGMENTS = frozenset({"text", "at", "reply"})


@dataclass(frozen=True, slots=True)
class MessageBufferConfig:
    enabled: bool = False
    debounce_seconds: float = 1.2
    empty_mention_seconds: float = 2.5
    max_wait_seconds: float = 4.0
    max_messages: int = 8
    max_chars: int = 4000
    max_pending_groups: int = 64

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise SocialConfigurationError("SOCIAL_BUFFER_ENABLED 必须是布尔值")
        for name, value in (
            ("DEBOUNCE_SECONDS", self.debounce_seconds),
            ("EMPTY_MENTION_SECONDS", self.empty_mention_seconds),
            ("MAX_WAIT_SECONDS", self.max_wait_seconds),
        ):
            if type(value) not in (int, float) or not 0 < value <= 60:
                raise SocialConfigurationError(f"SOCIAL_BUFFER_{name} 必须大于 0 且不超过 60 秒")
        if self.debounce_seconds > self.max_wait_seconds:
            raise SocialConfigurationError("SOCIAL_BUFFER_DEBOUNCE_SECONDS 不能超过 SOCIAL_BUFFER_MAX_WAIT_SECONDS")
        if self.empty_mention_seconds > self.max_wait_seconds:
            raise SocialConfigurationError(
                "SOCIAL_BUFFER_EMPTY_MENTION_SECONDS 不能超过 SOCIAL_BUFFER_MAX_WAIT_SECONDS"
            )
        for name, value, upper in (
            ("MAX_MESSAGES", self.max_messages, 32),
            ("MAX_CHARS", self.max_chars, 8000),
            ("MAX_PENDING_GROUPS", self.max_pending_groups, 256),
        ):
            if type(value) is not int or not 1 <= value <= upper:
                raise SocialConfigurationError(f"SOCIAL_BUFFER_{name} 必须是 1 到 {upper} 的整数")

    @classmethod
    def from_settings(cls, values: Mapping[str, str | None]) -> "MessageBufferConfig":
        defaults = cls()
        return cls(
            enabled=read_social_flag(values, "SOCIAL_BUFFER_ENABLED"),
            debounce_seconds=read_social_number(
                values, "SOCIAL_BUFFER_DEBOUNCE_SECONDS", defaults.debounce_seconds, float,
            ),
            empty_mention_seconds=read_social_number(
                values, "SOCIAL_BUFFER_EMPTY_MENTION_SECONDS", defaults.empty_mention_seconds, float,
            ),
            max_wait_seconds=read_social_number(
                values, "SOCIAL_BUFFER_MAX_WAIT_SECONDS", defaults.max_wait_seconds, float,
            ),
            max_messages=read_social_number(values, "SOCIAL_BUFFER_MAX_MESSAGES", defaults.max_messages, int),
            max_chars=read_social_number(values, "SOCIAL_BUFFER_MAX_CHARS", defaults.max_chars, int),
            max_pending_groups=read_social_number(
                values, "SOCIAL_BUFFER_MAX_PENDING_GROUPS", defaults.max_pending_groups, int,
            ),
        )


@dataclass(frozen=True, slots=True)
class BufferedMessage:
    message: NormalizedMessage = field(repr=False)
    reference: RegisteredBotMessage | None = field(default=None, repr=False)
    text_truncated: bool = False

    @property
    def text(self) -> str:
        return self.message.text.strip()


@dataclass(frozen=True, slots=True)
class PendingTurn:
    pending_turn_id: str
    key: GroupKey = field(repr=False)
    sender_id: int = field(repr=False)
    source: str
    trigger: BufferedMessage = field(repr=False)
    messages: tuple[BufferedMessage, ...] = field(repr=False)
    created_at: float
    last_at: float
    deadline: float
    expires_at: float
    char_count: int


@dataclass(frozen=True, slots=True)
class FrozenBatch:
    turn: PendingTurn
    reason: str

    @property
    def task(self) -> str:
        return "\n".join(part.text for part in self.turn.messages)


@dataclass(frozen=True, slots=True)
class BufferUpdate:
    status: str
    reason: str
    turn: PendingTurn | None = None
    batch: FrozenBatch | None = None


def _trusted_reference(part: BufferedMessage, key: GroupKey) -> bool:
    reference = part.reference
    message = part.message
    return (
        isinstance(reference, RegisteredBotMessage)
        and message.reply_to is not None
        and reference.key == key
        and reference.message_id == message.reply_to
        and reference.message_id != message.message_id
    )


def _continuation_rejection(part: BufferedMessage, key: GroupKey) -> str | None:
    message = part.message
    if not part.text and not part.text_truncated:
        return "empty_text"
    if any(target != message.bot_id for target in message.mentions):
        return "other_mention"
    has_reference = message.reply_to is not None or "reply" in message.segment_types or part.reference is not None
    if has_reference and not _trusted_reference(part, key):
        return "untrusted_reply"
    return None


class PendingTurnManager:
    """Bounded collection windows with synchronous state transitions."""

    def __init__(self, config: MessageBufferConfig, *, clock: Callable[[], float] = monotonic) -> None:
        self._config = config
        self._clock = clock
        self._turns: dict[GroupKey, PendingTurn] = {}
        self._closed = False

    def get(self, key: GroupKey) -> PendingTurn | None:
        return self._turns.get(key)

    def __len__(self) -> int:
        return len(self._turns)

    def offer(self, part: BufferedMessage, *, source: Literal["mention"] | None = None) -> BufferUpdate:
        if self._closed or not self._config.enabled:
            return BufferUpdate("ignored", "closed" if self._closed else "disabled")

        message = part.message
        if (
            message.chat_type != "group"
            or type(message.platform) is not str or not message.platform
            or type(message.bot_id) is not str or not message.bot_id or message.bot_id == "all"
            or type(message.chat_id) is not int or message.chat_id <= 0
            or type(message.sender_id) is not int or message.sender_id <= 0 or str(message.sender_id) == message.bot_id
            or type(message.message_id) is not int
            or type(message.text) is not str
        ):
            return BufferUpdate("rejected", "invalid_message")

        key = GroupKey(message.platform, message.bot_id, message.chat_id)
        now = self._clock()
        turn = self._turns.get(key)
        if turn is not None and now >= turn.deadline:
            return self._finish_due(turn, now)
        if source is not None and (source != "mention" or message.bot_id not in message.mentions):
            return BufferUpdate("rejected", "invalid_wakeup", turn)
        if turn is None:
            if source is None:
                return BufferUpdate("ignored", "no_pending")
            return self._create(part, key, now)

        if message.sender_id != turn.sender_id:
            status = "rejected" if source is not None else "ignored"
            return BufferUpdate(status, "other_sender", turn)
        if (
            message.message_id == turn.trigger.message.message_id
            or any(message.message_id == entry.message.message_id for entry in turn.messages)
        ):
            return BufferUpdate("ignored", "duplicate_message", turn)
        if (reason := _continuation_rejection(part, key)) is not None:
            return BufferUpdate("rejected", reason, turn)
        return self._append(turn, part, now)

    def freeze_due(self, key: GroupKey, pending_turn_id: str) -> BufferUpdate | None:
        turn = self._turns.get(key)
        if turn is None or turn.pending_turn_id != pending_turn_id:
            return None
        now = self._clock()
        return self._finish_due(turn, now) if now >= turn.deadline else None

    def cancel(self, key: GroupKey, sender_id: int) -> BufferUpdate | None:
        turn = self._turns.get(key)
        if turn is None or turn.sender_id != sender_id:
            return None
        del self._turns[key]
        return BufferUpdate("cancelled", "explicit_command", turn)

    def close(self) -> tuple[PendingTurn, ...]:
        self._closed = True
        turns = tuple(self._turns.values())
        self._turns.clear()
        return turns

    def _create(self, part: BufferedMessage, key: GroupKey, now: float) -> BufferUpdate:
        message = part.message
        if any(target != message.bot_id for target in message.mentions):
            return BufferUpdate("rejected", "other_mention")
        if part.text_truncated:
            return BufferUpdate("rejected", "text_truncated")
        text = part.text
        if not text and any(kind not in _EMPTY_MENTION_SEGMENTS for kind in message.segment_types):
            return BufferUpdate("rejected", "empty_media")
        if len(text) > self._config.max_chars:
            return BufferUpdate("rejected", "character_overflow")
        if len(self._turns) >= self._config.max_pending_groups:
            return BufferUpdate("rejected", "pending_capacity")

        # Independent @ may start a task with an unknown quote, as in D3.
        # Only a verified same-group reference is carried into the batch.
        if part.reference is not None and not _trusted_reference(part, key):
            part = replace(part, reference=None)
        expiry = now + self._config.max_wait_seconds
        delay = self._config.debounce_seconds if text else self._config.empty_mention_seconds
        turn = PendingTurn(
            pending_turn_id=uuid4().hex, key=key, sender_id=message.sender_id, source="mention",
            trigger=part, messages=(part,) if text else (), created_at=now, last_at=now,
            deadline=min(now + delay, expiry), expires_at=expiry, char_count=len(text),
        )
        return self._save(turn, "created", "mention")

    def _append(self, turn: PendingTurn, part: BufferedMessage, now: float) -> BufferUpdate:
        separator_chars = 1 if turn.messages else 0
        chars = turn.char_count + separator_chars + len(part.text)
        if part.text_truncated or chars > self._config.max_chars:
            reason = "text_truncated" if part.text_truncated else "character_overflow"
            result = self._finish(turn, reason)
            return replace(result, status="rejected") if result.batch is not None else result
        updated = replace(
            turn, messages=(*turn.messages, part), last_at=now,
            deadline=min(now + self._config.debounce_seconds, turn.expires_at), char_count=chars,
        )
        return self._save(updated, "appended", "continuation")

    def _save(self, turn: PendingTurn, status: str, reason: str) -> BufferUpdate:
        if len(turn.messages) >= self._config.max_messages:
            return self._finish(turn, "message_capacity")
        if turn.char_count >= self._config.max_chars:
            return self._finish(turn, "character_capacity")
        self._turns[turn.key] = turn
        return BufferUpdate(status, reason, turn)

    def _finish_due(self, turn: PendingTurn, now: float) -> BufferUpdate:
        if not turn.messages:
            reason = "empty_timeout"
        elif now >= turn.expires_at:
            reason = "max_wait"
        else:
            reason = "debounce"
        return self._finish(turn, reason)

    def _finish(self, turn: PendingTurn, reason: str) -> BufferUpdate:
        self._turns.pop(turn.key, None)
        if not turn.messages:
            return BufferUpdate("discarded", reason, turn)
        return BufferUpdate("frozen", reason, turn, FrozenBatch(turn, reason))
