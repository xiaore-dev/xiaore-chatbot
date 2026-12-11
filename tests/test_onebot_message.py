from dataclasses import FrozenInstanceError

import pytest
from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message, MessageSegment, PrivateMessageEvent

from chatbot.onebot_message import has_structured_bot_reply, looks_like_command, mentions_current_bot, normalize_onebot_message
from chatbot.perception import NormalizedMessage


def build_event(segments, *, private=False):
    fields = {
        "time": 1_775_000_001,
        "self_id": 1234567,
        "post_type": "message",
        "message_type": "private" if private else "group",
        "sub_type": "friend" if private else "normal",
        "message_id": -73,
        "user_id": 2345678,
        "message": segments,
        "raw_message": "raw payload never used",
        "font": 0,
        "sender": {"user_id": 2345678, "nickname": "private profile"},
    }
    if private:
        return PrivateMessageEvent.model_validate(fields)
    return GroupMessageEvent.model_validate({**fields, "group_id": 3456789})


def text(content):
    return {"type": "text", "data": {"text": content}}


@pytest.mark.parametrize(("segment", "expected"), [
    ({"type": "at", "data": {"qq": "1234567"}}, True),
    ({"type": "at", "data": {"qq": 1234567}}, True),
    ({"type": "at", "data": {"qq": "99999"}}, False),
    ({"type": "at", "data": {"qq": "all"}}, False),
    (text("[CQ:at,qq=1234567]"), False),
])
def test_group_command_mention_uses_original_segments_after_onebot_preprocessing(segment, expected):
    event = build_event([segment, text(" /agent hello")])
    event.message = Message("/agent hello")
    assert mentions_current_bot(event, "1234567") is expected
    assert not mentions_current_bot(event, "99999")


def test_adjacent_quote_mention_does_not_count_as_a_separate_mention():
    reply = {"type": "reply", "data": {"id": "99"}}
    mention = {"type": "at", "data": {"qq": "1234567"}}
    body = text("帮我计算")
    assert not mentions_current_bot(build_event([reply, mention, body]), "1234567")
    assert mentions_current_bot(build_event([reply, mention, body, mention]), "1234567")


def test_normalize_group_preserves_original_onebot_segments():
    event = build_event([
        {"type": "reply", "data": {"id": "-8"}},
        {"type": "at", "data": {"qq": "1234567"}},
        text(" 你好 "),
        {"type": "at", "data": {"qq": "6777777"}},
        text(" [CQ:at,qq=9876543]\n"),
        {"type": "image", "data": {"url": "https://example.invalid/private-image"}},
        {"type": "record", "data": {"file": "private-record"}},
        {"type": "face", "data": {"id": "9"}},
        {"type": "at", "data": {"qq": "all"}},
        {"type": "at", "data": {"qq": "1234567"}},
        {"type": "private-unknown-kind", "data": {"secret": "private-segment"}},
    ])
    event.message = Message("changed by OneBot routing")

    result = normalize_onebot_message(event, bot_id="1234567", max_chars=100)

    assert result == NormalizedMessage(
        platform="qq",
        bot_id="1234567",
        chat_type="group",
        chat_id=3456789,
        sender_id=2345678,
        message_id=-73,
        text=" 你好  [CQ:at,qq=9876543]\n",
        mentions=("1234567", "6777777", "all"),
        reply_to=-8,
        segment_types=("reply", "at", "text", "at", "text", "image", "record", "face", "at", "at", "unknown"),
        timestamp=1_775_000_001,
    )
    assert event.message.extract_plain_text() == "changed by OneBot routing"
    assert event.original_message[0].type == "reply"
    with pytest.raises(FrozenInstanceError):
        result.text = "new text"


def test_native_cq_parser_distinguishes_escaped_text_from_structured_codes():
    event = build_event("&#91;CQ:at,qq=77777&#93;[CQ:at,qq=1234567][CQ:reply,id=49]")

    result = normalize_onebot_message(event, bot_id="1234567", max_chars=100)

    assert result.text == "[CQ:at,qq=77777]"
    assert result.mentions == ("1234567",)
    assert result.reply_to == 49
    assert result.segment_types == ("text", "at", "reply")


@pytest.mark.parametrize(("segments", "structured", "expected"), [
    ([{"type": "reply", "data": {"id": "49"}}, text("这句接得上")], True, True),
    ([
        {"type": "reply", "data": {"id": 49, "user_id": "1234567", "group_id": 3456789}},
        {"type": "at", "data": {"qq": "1234567"}}, text("这句接得上"),
    ], True, True),
    ([{"type": "reply", "data": {"id": "49", "group_id": "88"}}, text("别群")], True, False),
    ([{"type": "reply", "data": {"id": "49", "qq": "88"}}, text("非本账号")], True, False),
    ([
        {"type": "reply", "data": {"id": "49"}},
        {"type": "at", "data": {"qq": "9988"}}, text("独立提及"),
    ], True, False),
    ([
        {"type": "reply", "data": {"id": "49"}}, text("独立提及"),
        {"type": "at", "data": {"qq": "1234567"}},
    ], True, False),
    ([
        {"type": "reply", "data": {"id": "49"}},
        {"type": "reply", "data": {"id": "49"}}, text("重复引用"),
    ], True, False),
    ([text("[CQ:reply,id=49]只有文本")], True, False),
    ("[CQ:reply,id=49]从字符串解析出的段", False, False),
])
def test_social_quote_requires_structured_wire_and_matches_reported_scope(segments, structured, expected):
    event = build_event(segments)
    event.__dict__["_social_structured_message"] = structured
    result = normalize_onebot_message(event, bot_id="1234567", max_chars=100)
    assert has_structured_bot_reply(event, result) is expected


def test_normalize_private_and_cap_text_by_characters():
    event = build_event([text(" 海"), text("风🙂"), text("保留限额外")], private=True)

    result = normalize_onebot_message(event, bot_id="1234567", max_chars=4)

    assert result.chat_type == "private"
    assert result.chat_id == result.sender_id == 2345678
    assert result.text == " 海风🙂"
    assert result.segment_types == ("text", "text", "text")


@pytest.mark.parametrize(("segments", "types"), [
    ([], ()),
    ([text("")], ("text",)),
    ([{"type": "image", "data": {}}, {"type": "unrecognized", "data": {}}], ("image", "unknown")),
])
def test_normalize_empty_and_non_text_messages(segments, types):
    result = normalize_onebot_message(build_event(segments), bot_id="1234567", max_chars=10)

    assert result.text == ""
    assert result.mentions == ()
    assert result.reply_to is None
    assert result.segment_types == types


def test_malformed_segment_data_is_ignored_without_losing_valid_data():
    event = build_event([
        {"type": "reply", "data": {"id": "bad"}},
        {"type": "reply", "data": {"id": True}},
        {"type": "reply", "data": {"id": -2}},
        {"type": "reply", "data": {"id": 99}},
        {"type": "at", "data": {"qq": "not a member"}},
        {"type": "at", "data": {"qq": -11}},
        {"type": "at", "data": {"qq": True}},
        {"type": "at", "data": {"qq": "١٢٣"}},
        {"type": "at", "data": {"qq": 381}},
        {"type": "text", "data": {"text": {"private": "invalid"}}},
        text("剩余正文"),
    ])
    event.original_message.append(MessageSegment("text", None))
    event.original_message.append(MessageSegment(None, {}))

    result = normalize_onebot_message(event, bot_id="1234567", max_chars=20)

    assert result.reply_to == -2
    assert result.mentions == ("381",)
    assert result.text == "剩余正文"
    assert result.segment_types[-3:] == ("text", "text", "unknown")


@pytest.mark.parametrize("update", [
    {"self_id": 88},
    {"group_id": -1},
    {"user_id": True},
    {"message_id": "1"},
    {"time": -1},
    {"message_type": "private"},
    {"original_message": None},
])
def test_normalize_rejects_invalid_event_identity(update):
    event = build_event([text("hi")]).model_copy(update=update)
    assert normalize_onebot_message(event, bot_id="1234567", max_chars=10) is None


def test_normalize_rejects_incomplete_or_unsupported_event():
    assert normalize_onebot_message(GroupMessageEvent.model_construct(), bot_id="1234567", max_chars=10) is None
    assert normalize_onebot_message(object(), bot_id="1234567", max_chars=10) is None


@pytest.mark.parametrize("segments", [
    [text(" \t/agent 测试")],
    [text("/agent无空格")],
    [text("/不存在")],
    [text("!time")],
    [text("RoBoT，/choose 甲 乙")],
    [text("Robot，"), text("/"), text("agent")],
    [{"type": "at", "data": {"qq": "1234567"}}, text(" \n/agent 测试")],
    [{"type": "reply", "data": {"id": "1"}}, text(" /agent 测试")],
])
def test_looks_like_command_handles_legacy_router_prefixes(segments):
    event = build_event(segments)
    assert looks_like_command(event, prefixes={"/", "!"}, nicknames={"Robot"})


@pytest.mark.parametrize("segments", [
    [],
    [text("Robot 一起讨论 /agent 用法")],
    [text("正文 /agent 点菜")],
    [text("[CQ:at,qq=1234567] 你好")],
    [{"type": "at", "data": {"qq": "1234567"}}, text("你好")],
    [{"type": "reply", "data": {"id": "10"}}, text("谢谢")],
    [{"type": "image", "data": {"url": "/agent 测试"}}],
])
def test_looks_like_command_ignores_normal_text_or_media_data(segments):
    event = build_event(segments)
    assert not looks_like_command(event, prefixes={"/", "!"}, nicknames={"Robot"})


def test_looks_like_command_checks_current_message_after_onebot_transformation():
    event = build_event([text("original")])
    event.message = Message("/hello")
    assert looks_like_command(event, prefixes={"/"})
