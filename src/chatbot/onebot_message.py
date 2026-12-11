import re
from collections.abc import Collection
from typing import Literal

from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message, MessageSegment, PrivateMessageEvent

from .perception import NormalizedMessage


type OneBotMessageEvent = GroupMessageEvent | PrivateMessageEvent

_SEGMENT_TYPES = frozenset({
    "text", "face", "image", "record", "video", "at", "rps", "dice", "shake", "poke",
    "anonymous", "share", "contact", "location", "music", "reply", "forward", "node",
    "xml", "json",
})
_MIN_ID = -(2**63)
_MAX_ID = 2**63 - 1


def _segment_id(value: object) -> int | None:
    if isinstance(value, str):
        digits = value.removeprefix("-")
        if not (0 < len(digits) <= 19 and digits.isascii() and digits.isdecimal()):
            return None
        value = int(value)
    if type(value) is int and _MIN_ID <= value <= _MAX_ID:
        return value
    return None


def _segment_text(segment: MessageSegment) -> str:
    if segment.is_text() and isinstance(segment.data, dict):
        text = segment.data.get("text")
        if isinstance(text, str):
            return text
    return ""


def _mention_target(segment: MessageSegment) -> str | None:
    if segment.type != "at" or not isinstance(segment.data, dict):
        return None
    target = segment.data.get("qq")
    if target == "all":
        return "all"
    target_id = _segment_id(target)
    return str(target_id) if target_id is not None and target_id > 0 else None


def describe_mention_segments(message: Message, bot_id: str) -> str:
    """Summarize packet structure without including any received strings or IDs."""
    kinds = []
    for segment in message[:24]:
        kind = segment.type if segment.type in _SEGMENT_TYPES else "unknown"
        if kind == "at":
            target = _mention_target(segment)
            raw_target = segment.data.get("qq") if isinstance(segment.data, dict) else None
            value_type = {str: "str", int: "int", type(None): "missing"}.get(type(raw_target), "other")
            match = "self" if target == bot_id else "all" if target == "all" else "other" if target else "invalid"
            kind = f"at:{match}:{value_type}"
        kinds.append(kind)
    if len(message) > 24:
        kinds.append("more")
    return ",".join(kinds) or "empty"


def mentions_current_bot(event: GroupMessageEvent, bot_id: str) -> bool:
    if str(event.self_id) != bot_id:
        return False
    follows_reply = False
    for segment in event.original_message:
        # OneBot treats an adjacent @ as the reply's sender mention.
        if not follows_reply and _mention_target(segment) == bot_id:
            return True
        follows_reply = segment.type == "reply"
    return False


def has_structured_bot_reply(event: GroupMessageEvent, message: NormalizedMessage) -> bool:
    """Accept an actual reply segment. The continuation state verifies its confirmed anchor."""
    segments = event.original_message
    if (
        getattr(event, "_social_structured_message", False) is not True or not segments
        or segments[0].type != "reply" or message.reply_to is None or str(event.self_id) != message.bot_id
        or event.group_id != message.chat_id
    ):
        return False
    reply = segments[0].data
    if not isinstance(reply, dict) or _segment_id(reply.get("id")) != message.reply_to:
        return False
    for field, expected in (("group_id", event.group_id), ("user_id", event.self_id), ("qq", event.self_id)):
        if field in reply and _segment_id(reply[field]) != expected:
            return False
    start = 2 if len(segments) > 1 and _mention_target(segments[1]) == message.bot_id else 1
    return start < len(segments) and all(segment.is_text() for segment in segments[start:])


def exceeds_text_limit(event: OneBotMessageEvent, max_chars: int) -> bool:
    remaining = max_chars
    for segment in event.original_message:
        remaining -= len(_segment_text(segment))
        if remaining < 0:
            return True
    return False


def looks_like_command(
    event: OneBotMessageEvent, *, prefixes: Collection[str], nicknames: Collection[str] = (),
) -> bool:
    """Keep command-shaped messages out of passive perception before or after adapter routing."""
    starts = tuple(prefixes)
    for message in (getattr(event, "original_message", None), getattr(event, "message", None)):
        if not isinstance(message, Message):
            continue
        text = "".join(_segment_text(segment) for segment in message if isinstance(segment, MessageSegment))
        text = text.lstrip()
        if text and text.startswith(starts):
            return True
        # OneBot removes a configured leading nickname from the routed message.
        for nickname in nicknames:
            match = re.match(re.escape(nickname) + r"[\s,，]*", text, re.IGNORECASE)
            if match and text[match.end():].startswith(starts):
                return True
    return False


def normalize_onebot_message(
    event: OneBotMessageEvent, *, bot_id: str, max_chars: int,
) -> NormalizedMessage | None:
    """Read structured OneBot segments while preserving the original event."""
    if not isinstance(event, (GroupMessageEvent, PrivateMessageEvent)):
        return None
    if type(max_chars) is not int or max_chars < 1:
        return None

    chat_type: Literal["group", "private"] = "group" if isinstance(event, GroupMessageEvent) else "private"
    message = getattr(event, "original_message", None)
    sender_id = getattr(event, "user_id", None)
    chat_id = getattr(event, "group_id", None) if chat_type == "group" else sender_id
    message_id = getattr(event, "message_id", None)
    timestamp = getattr(event, "time", None)
    self_id = getattr(event, "self_id", None)
    if (
        not isinstance(message, Message)
        or getattr(event, "message_type", None) != chat_type
        or not all(type(value) is int and 0 < value <= _MAX_ID for value in (sender_id, chat_id, self_id))
        or type(message_id) is not int or not _MIN_ID <= message_id <= _MAX_ID
        or type(timestamp) is not int or not 0 <= timestamp <= _MAX_ID
        or not isinstance(bot_id, str) or _segment_id(bot_id) != self_id
    ):
        return None

    text_parts: list[str] = []
    mentions: dict[str, None] = {}
    segment_types: list[str] = []
    reply_to = None
    remaining = max_chars
    for segment in message:
        if not isinstance(segment, MessageSegment):
            segment_types.append("unknown")
            continue
        kind = segment.type
        segment_types.append(kind if isinstance(kind, str) and kind in _SEGMENT_TYPES else "unknown")
        if kind == "text" and remaining:
            part = _segment_text(segment)[:remaining]
            text_parts.append(part)
            remaining -= len(part)
        elif kind == "at" and (target := _mention_target(segment)) is not None:
            mentions[target] = None
        elif kind == "reply" and reply_to is None and isinstance(segment.data, dict):
            reply_to = _segment_id(segment.data.get("id"))

    return NormalizedMessage(
        platform="qq",
        bot_id=str(self_id),
        chat_type=chat_type,
        chat_id=chat_id,
        sender_id=sender_id,
        message_id=message_id,
        text="".join(text_parts),
        mentions=tuple(mentions),
        reply_to=reply_to,
        segment_types=tuple(segment_types),
        timestamp=timestamp,
    )
