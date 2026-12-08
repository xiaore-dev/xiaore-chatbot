import json
import re
from bisect import bisect_right
from dataclasses import dataclass, field

from .group_context import GroupContextSnapshot, GroupKey
from .perception import NormalizedMessage
from .wakeup import RegisteredBotMessage


MAX_SOCIAL_PAYLOAD_BYTES = 32768
_SEGMENT_KIND = re.compile(r"[a-z][a-z0-9_]{0,31}")


@dataclass(frozen=True, slots=True)
class SocialContext:
    payload: str = field(repr=False)
    revision: int
    message_count: int
    char_count: int
    serialized_bytes: int


def _same_group(message: NormalizedMessage, key: GroupKey) -> bool:
    return (
        isinstance(message, NormalizedMessage)
        and message.chat_type == "group"
        and (message.platform, message.bot_id, message.chat_id) == (key.platform, key.bot_id, key.chat_id)
    )


def _recent_messages(
    snapshot: GroupContextSnapshot, trigger: NormalizedMessage, max_messages: int, max_chars: int,
) -> list[NormalizedMessage]:
    messages = []
    seen = {trigger.message_id}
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


def _encode(
    newest_first: list[NormalizedMessage], trigger: NormalizedMessage, task: str,
    reference: RegisteredBotMessage | None,
) -> bytes:
    members = {trigger.bot_id: "bot", "all": "all"}
    message_labels = {trigger.message_id: "current"}
    if reference is not None:
        message_labels[reference.message_id] = "bot_reply"
    for position, message in enumerate(newest_first, start=1):
        message_labels.setdefault(message.message_id, f"message_{position}")

    def member(value: int | str) -> str:
        return members.setdefault(str(value), f"member_{len(members) - 1}")

    def row(message: NormalizedMessage, label: str, text: str) -> dict[str, object]:
        sender = member(message.sender_id)
        mentions = [member(target) for target in message.mentions]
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

    current = row(trigger, "current", task)
    rows = [
        row(message, f"message_{position}", message.text)
        for position, message in enumerate(newest_first, start=1)
    ]
    data: dict[str, object] = {
        "kind": "group_wakeup", "context": list(reversed(rows)), "current": current,
    }
    if reference is not None:
        data["reference"] = {
            "id": "bot_reply", "sender": "bot", "source": reference.source, "text": reference.text,
        }
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace")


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
    if type(max_messages) is not int or max_messages < 1 or type(max_chars) is not int or max_chars < 1:
        raise ValueError("Social context limits must be positive integers.")
    if not isinstance(trigger.text, str) or not (task := trigger.text.strip()):
        raise ValueError("Wakeup message must contain a text task.")
    if reference is not None and (
        reference.key != snapshot.key
        or reference.message_id != trigger.reply_to
        or reference.message_id == trigger.message_id
    ):
        reference = None

    history = _recent_messages(snapshot, trigger, max_messages, max_chars)
    payload = _encode(history, trigger, task, reference)
    if len(payload) > MAX_SOCIAL_PAYLOAD_BYTES:
        if len(_encode([], trigger, task, reference)) > MAX_SOCIAL_PAYLOAD_BYTES:
            raise ValueError("Wakeup message exceeds the social payload byte limit.")

        # Adding older rows preserves the newer aliases. It can add a row and resolve
        # reply targets, both of which increase the encoded size.
        count = bisect_right(
            range(len(history)), MAX_SOCIAL_PAYLOAD_BYTES,
            key=lambda count: len(_encode(history[:count], trigger, task, reference)),
        ) - 1
        history = history[:count]
        payload = _encode(history, trigger, task, reference)

    return SocialContext(
        payload.decode("utf-8"), snapshot.revision, len(history),
        sum(len(message.text) for message in history), len(payload),
    )
