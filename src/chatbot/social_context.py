import json
import re
from bisect import bisect_right
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .group_context import GroupContextSnapshot, GroupKey
from .perception import NormalizedMessage
from .wakeup import RegisteredBotMessage

if TYPE_CHECKING:
    from .message_buffer import FrozenBatch


MAX_SOCIAL_PAYLOAD_BYTES = 32768
_SEGMENT_KIND = re.compile(r"[a-z][a-z0-9_]{0,31}")


@dataclass(frozen=True, slots=True)
class SocialContext:
    payload: str = field(repr=False)
    revision: int
    message_count: int
    char_count: int
    serialized_bytes: int
    history_message_ids: tuple[int, ...] = field(default=(), repr=False, compare=False)


def _same_group(message: NormalizedMessage, key: GroupKey) -> bool:
    return (
        isinstance(message, NormalizedMessage)
        and message.chat_type == "group"
        and (message.platform, message.bot_id, message.chat_id) == (key.platform, key.bot_id, key.chat_id)
    )


def _recent_messages(
    snapshot: GroupContextSnapshot, excluded_ids: Collection[int], max_messages: int, max_chars: int,
) -> list[NormalizedMessage]:
    messages = []
    seen = set(excluded_ids)
    for message in reversed(snapshot.messages):
        if not _same_group(message, snapshot.key) or message.message_id in seen:
            continue
        if not isinstance(message.text, str):
            continue
        if len(messages) == max_messages or len(message.text) > max_chars:
            break
        messages.append(message)
        seen.add(message.message_id)
        max_chars -= len(message.text)
    return messages


def _member_label(members: dict[str, str], value: int | str) -> str:
    return members.setdefault(str(value), f"member_{len(members) - 1}")


def _message_row(
    message: NormalizedMessage, label: str, text: str,
    members: dict[str, str], message_labels: dict[int, str],
) -> dict[str, object]:
    sender = _member_label(members, message.sender_id)
    mentions = [_member_label(members, target) for target in message.mentions]
    reply_to = message_labels.get(message.reply_to) if message.reply_to != message.message_id else None
    reply_status = "none"
    if message.reply_to is not None:
        reply_status = "resolved" if reply_to is not None else "unresolved"
    return {
        "id": label, "sender": sender, "text": text, "mentions": mentions,
        "reply_to": reply_to, "reply_status": reply_status,
        "segment_types": [
            kind if _SEGMENT_KIND.fullmatch(kind) else "unknown"
            for kind in message.segment_types
        ],
    }


def _label_history(newest_first: list[NormalizedMessage], message_labels: dict[int, str]) -> None:
    for position, message in enumerate(newest_first, start=1):
        message_labels.setdefault(message.message_id, f"message_{position}")


def _history_rows(
    newest_first: list[NormalizedMessage], members: dict[str, str], message_labels: dict[int, str],
) -> list[dict[str, object]]:
    rows = [
        _message_row(message, f"message_{position}", message.text, members, message_labels)
        for position, message in enumerate(newest_first, start=1)
    ]
    return list(reversed(rows))


def _reference_row(reference: RegisteredBotMessage, label: str) -> dict[str, object]:
    return {"id": label, "sender": "bot", "source": reference.source, "text": reference.text}


def _json_bytes(data: dict[str, object]) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace")


def _encode(
    newest_first: list[NormalizedMessage], trigger: NormalizedMessage, task: str,
    reference: RegisteredBotMessage | None,
) -> bytes:
    members = {trigger.bot_id: "bot", "all": "all"}
    message_labels = {trigger.message_id: "current"}
    if reference is not None:
        message_labels[reference.message_id] = "bot_reply"
    _label_history(newest_first, message_labels)

    current = _message_row(trigger, "current", task, members, message_labels)
    data: dict[str, object] = {
        "kind": "group_wakeup", "context": _history_rows(newest_first, members, message_labels),
        "current": current,
    }
    if reference is not None:
        data["reference"] = _reference_row(reference, "bot_reply")
    return _json_bytes(data)


def _bounded_context(
    snapshot: GroupContextSnapshot, history: list[NormalizedMessage],
    encode: Callable[[list[NormalizedMessage]], bytes],
) -> SocialContext:
    payload = encode(history)
    if len(payload) > MAX_SOCIAL_PAYLOAD_BYTES:
        if len(encode([])) > MAX_SOCIAL_PAYLOAD_BYTES:
            raise ValueError("Wakeup message exceeds the social payload byte limit.")

        # Older rows preserve newer aliases and can resolve reply targets, so
        # adding them only increases encoded size.
        count = bisect_right(
            range(len(history)), MAX_SOCIAL_PAYLOAD_BYTES,
            key=lambda count: len(encode(history[:count])),
        ) - 1
        history = history[:count]
        payload = encode(history)

    return SocialContext(
        payload.decode("utf-8"), snapshot.revision, len(history),
        sum(len(message.text) for message in history), len(payload),
        history_message_ids=tuple(message.message_id for message in reversed(history)),
    )


def _validate_context_limits(max_messages: int, max_chars: int) -> None:
    if type(max_messages) is not int or max_messages < 1 or type(max_chars) is not int or max_chars < 1:
        raise ValueError("Social context limits must be positive integers.")


def build_social_context(
    snapshot: GroupContextSnapshot,
    trigger: NormalizedMessage,
    *,
    max_messages: int,
    max_chars: int,
    reference: RegisteredBotMessage | None = None,
) -> SocialContext:
    """Build one bounded user-message payload with aliases local to this snapshot."""
    if not _same_group(trigger, snapshot.key):
        raise ValueError("Wakeup message must belong to the snapshot group.")
    _validate_context_limits(max_messages, max_chars)
    if not isinstance(trigger.text, str) or not (task := trigger.text.strip()):
        raise ValueError("Wakeup message must contain a text task.")
    if reference is not None and (
        reference.key != snapshot.key
        or reference.message_id != trigger.reply_to
        or reference.message_id == trigger.message_id
    ):
        reference = None

    history = _recent_messages(snapshot, {trigger.message_id}, max_messages, max_chars)
    return _bounded_context(snapshot, history, lambda rows: _encode(rows, trigger, task, reference))


def _encode_batch(
    newest_first: list[NormalizedMessage], batch: "FrozenBatch",
    references: tuple[RegisteredBotMessage, ...],
) -> bytes:
    turn = batch.turn
    members = {turn.key.bot_id: "bot", "all": "all"}
    message_labels = {
        part.message.message_id: f"current_{position}"
        for position, part in enumerate(turn.messages, start=1)
    }
    trigger = turn.trigger.message
    empty_trigger = trigger.message_id not in message_labels
    if empty_trigger:
        message_labels[trigger.message_id] = "trigger"
    reference_rows = []
    for position, reference in enumerate(references, start=1):
        label = "bot_reply" if position == 1 else f"bot_reply_{position}"
        message_labels[reference.message_id] = label
        reference_rows.append(_reference_row(reference, label))
    _label_history(newest_first, message_labels)

    current = {
        "sender": _member_label(members, turn.sender_id), "source": turn.source,
        "messages": [
            _message_row(part.message, message_labels[part.message.message_id], part.text, members, message_labels)
            for part in turn.messages
        ],
    }
    if empty_trigger:
        metadata = _message_row(trigger, "trigger", "", members, message_labels)
        del metadata["text"]
        current["trigger"] = metadata

    data: dict[str, object] = {
        "kind": "group_wakeup", "context": _history_rows(newest_first, members, message_labels),
        "current": current,
    }
    if reference_rows:
        data["references"] = reference_rows
    return _json_bytes(data)


def build_buffered_context(
    snapshot: GroupContextSnapshot, batch: "FrozenBatch", *, max_messages: int, max_chars: int,
) -> SocialContext:
    """Build one bounded user-message payload while keeping the complete batch."""
    _validate_context_limits(max_messages, max_chars)
    turn = batch.turn
    trigger = turn.trigger.message
    if turn.key != snapshot.key or not _same_group(trigger, snapshot.key):
        raise ValueError("Buffered turn must belong to the snapshot group.")
    if (
        not turn.messages or turn.source != "mention"
        or trigger.sender_id != turn.sender_id or not isinstance(trigger.text, str)
    ):
        raise ValueError("Buffered turn must contain an explicitly requested text task.")
    if turn.trigger.text and turn.trigger != turn.messages[0]:
        raise ValueError("Buffered turn must begin with its nonempty trigger.")

    task_ids = set()
    for part in turn.messages:
        message = part.message
        if (
            not _same_group(message, turn.key) or message.sender_id != turn.sender_id
            or not isinstance(message.text, str) or not part.text or message.message_id in task_ids
        ):
            raise ValueError("Buffered task contains an invalid message.")
        task_ids.add(message.message_id)
    if not turn.trigger.text and trigger.message_id in task_ids:
        raise ValueError("Buffered task reuses the empty trigger identity.")
    task_ids.add(trigger.message_id)

    # A quote may only contribute text to the matching part of this same batch.
    references: dict[int, RegisteredBotMessage] = {}
    parts = turn.messages if turn.trigger.text else (turn.trigger, *turn.messages)
    for part in parts:
        reference = part.reference
        if (
            reference is not None and reference.key == turn.key
            and reference.message_id == part.message.reply_to and reference.message_id not in task_ids
        ):
            references.setdefault(reference.message_id, reference)

    history = _recent_messages(snapshot, task_ids | references.keys(), max_messages, max_chars)
    quotes = tuple(references.values())
    return _bounded_context(snapshot, history, lambda rows: _encode_batch(rows, batch, quotes))
