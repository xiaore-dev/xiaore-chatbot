from dataclasses import FrozenInstanceError, replace

import pytest

from chatbot.group_context import GroupKey
from chatbot.message_buffer import BufferedMessage, MessageBufferConfig, PendingTurnManager
from chatbot.perception import NormalizedMessage, SocialConfigurationError
from chatbot.wakeup import RegisteredBotMessage


GROUP = GroupKey("qq", "100", 200)


class FakeClock:
    now = 0.0

    def __call__(self):
        return self.now


def message(
    message_id=1,
    text="题目",
    *,
    key=GROUP,
    sender_id=300,
    mentions=(),
    reply_to=None,
    segment_types=("text",),
    reference=None,
    chat_type="group",
    text_truncated=False,
):
    return BufferedMessage(
        NormalizedMessage(
            platform=key.platform, bot_id=key.bot_id, chat_type=chat_type, chat_id=key.chat_id,
            sender_id=sender_id, message_id=message_id, text=text, mentions=mentions,
            reply_to=reply_to, segment_types=segment_types, timestamp=1_700_000_000,
        ),
        reference,
        text_truncated,
    )


def mention(message_id=1, text="题目", *, key=GROUP, **kwargs):
    return message(message_id, text, key=key, mentions=(key.bot_id,), **kwargs)


def registry_record(*, key=GROUP, message_id=101):
    return RegisteredBotMessage(key, message_id, "agent", 0, "引用正文", "registered-turn")


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def manager(clock):
    return PendingTurnManager(MessageBufferConfig(enabled=True), clock=clock)


def test_buffer_defaults_to_off():
    assert MessageBufferConfig.from_settings({}) == MessageBufferConfig()
    manager = PendingTurnManager(MessageBufferConfig())
    assert manager.offer(mention(), source="mention").reason == "disabled"
    assert len(manager) == 0


def test_buffer_reads_bundle_settings():
    config = MessageBufferConfig.from_settings({
        "SOCIAL_BUFFER_ENABLED": "true",
        "SOCIAL_BUFFER_DEBOUNCE_SECONDS": "0.25",
        "SOCIAL_BUFFER_EMPTY_MENTION_SECONDS": "0.5",
        "SOCIAL_BUFFER_MAX_WAIT_SECONDS": "1",
        "SOCIAL_BUFFER_MAX_MESSAGES": "2",
        "SOCIAL_BUFFER_MAX_CHARS": "200",
        "SOCIAL_BUFFER_MAX_PENDING_GROUPS": "3",
    })
    assert config == MessageBufferConfig(True, 0.25, 0.5, 1, 2, 200, 3)


@pytest.mark.parametrize(("settings", "field"), [
    ({"SOCIAL_BUFFER_ENABLED": "private-secret"}, "ENABLED"),
    ({"SOCIAL_BUFFER_DEBOUNCE_SECONDS": "0"}, "DEBOUNCE_SECONDS"),
    ({"SOCIAL_BUFFER_DEBOUNCE_SECONDS": "4.5"}, "DEBOUNCE_SECONDS"),
    ({"SOCIAL_BUFFER_EMPTY_MENTION_SECONDS": "nan"}, "EMPTY_MENTION_SECONDS"),
    ({"SOCIAL_BUFFER_EMPTY_MENTION_SECONDS": "4.5"}, "EMPTY_MENTION_SECONDS"),
    ({"SOCIAL_BUFFER_MAX_WAIT_SECONDS": "inf"}, "MAX_WAIT_SECONDS"),
    ({"SOCIAL_BUFFER_MAX_WAIT_SECONDS": "61"}, "MAX_WAIT_SECONDS"),
    ({"SOCIAL_BUFFER_MAX_MESSAGES": "33"}, "MAX_MESSAGES"),
    ({"SOCIAL_BUFFER_MAX_MESSAGES": "1.5"}, "MAX_MESSAGES"),
    ({"SOCIAL_BUFFER_MAX_CHARS": "-1"}, "MAX_CHARS"),
    ({"SOCIAL_BUFFER_MAX_CHARS": "8001"}, "MAX_CHARS"),
    ({"SOCIAL_BUFFER_MAX_PENDING_GROUPS": "257"}, "MAX_PENDING_GROUPS"),
])
def test_buffer_rejects_unsafe_settings(settings, field):
    with pytest.raises(SocialConfigurationError, match=f"SOCIAL_BUFFER_{field}") as caught:
        MessageBufferConfig.from_settings(settings)
    assert "private-secret" not in str(caught.value)


@pytest.mark.parametrize(("name", "value"), [
    ("enabled", 1),
    ("debounce_seconds", True),
    ("empty_mention_seconds", "2.5"),
    ("max_wait_seconds", 0),
    ("max_messages", True),
    ("max_chars", 1.5),
    ("max_pending_groups", 0),
])
def test_buffer_rejects_invalid_direct_values(name, value):
    with pytest.raises(SocialConfigurationError):
        MessageBufferConfig(**{name: value})


def test_only_a_verified_mention_may_open_a_group_turn(manager):
    assert manager.offer(message()).reason == "no_pending"
    assert manager.offer(message(2, "[CQ:at,qq=100]")).reason == "no_pending"
    assert manager.offer(message(3, reply_to=101, reference=registry_record())).reason == "no_pending"
    assert manager.offer(message(4), source="mention").reason == "invalid_wakeup"
    assert manager.offer(mention(5)).reason == "no_pending"

    first = mention(6, "  原始任务\n ")
    created = manager.offer(first, source="mention")
    turn = created.turn
    assert created.status == "created"
    assert turn.source == "mention"
    assert turn.pending_turn_id
    assert turn.trigger is first
    assert turn.messages == (first,)
    assert (turn.key, turn.sender_id) == (GROUP, 300)
    assert (turn.created_at, turn.last_at, turn.deadline, turn.expires_at) == (0, 0, 1.2, 4)
    assert turn.char_count == len("原始任务")
    assert manager.get(GROUP) is turn
    assert "原始任务" not in repr(created)
    with pytest.raises(FrozenInstanceError):
        turn.deadline = 99


def test_continuation_keeps_order_and_respects_original_hard_deadline(manager, clock):
    initial = manager.offer(mention(10, "首句"), source="mention").turn
    for arrival, message_id, body in ((1.0, 7, "中间"), (2.0, 23, "结尾"), (3.0, 6, "附注")):
        clock.now = arrival
        updated = manager.offer(message(message_id, body))
        assert updated.status == "appended"
        assert updated.turn.pending_turn_id == initial.pending_turn_id
        assert updated.turn.created_at == 0
        assert updated.turn.last_at == arrival
        assert updated.turn.expires_at == 4
        assert updated.turn.deadline == min(arrival + 1.2, 4)
    assert initial.messages == (initial.trigger,)
    clock.now = 3.999
    assert manager.freeze_due(GROUP, initial.pending_turn_id) is None
    clock.now = 4.0
    frozen = manager.freeze_due(GROUP, initial.pending_turn_id)
    assert frozen.status == "frozen"
    assert frozen.batch.reason == "max_wait"
    assert frozen.batch.task == "首句\n中间\n结尾\n附注"
    assert frozen.turn.char_count == len(frozen.batch.task)
    assert tuple(item.message.message_id for item in frozen.turn.messages) == (10, 7, 23, 6)
    assert manager.get(GROUP) is None
    assert manager.freeze_due(GROUP, initial.pending_turn_id) is None


def test_empty_mention_accepts_first_body_with_new_soft_deadline(manager, clock):
    anchor = mention(text=" \n ", segment_types=("at", "text"))
    turn = manager.offer(anchor, source="mention").turn
    assert turn.deadline == 2.5
    assert turn.messages == ()
    clock.now = 2.0
    appended = manager.offer(message(2, "  正文  "))
    assert appended.turn.created_at == 0
    assert appended.turn.deadline == 3.2
    assert appended.turn.expires_at == 4
    assert appended.turn.trigger is anchor
    clock.now = 3.2
    frozen = manager.freeze_due(GROUP, turn.pending_turn_id)
    assert frozen.batch.task == "正文"
    assert tuple(part.message.message_id for part in frozen.turn.messages) == (2,)
    assert frozen.reason == "debounce"


def test_empty_mention_expiry_discards_without_a_task(manager, clock):
    turn = manager.offer(mention(text="", segment_types=("at",)), source="mention").turn
    clock.now = 2.5
    result = manager.freeze_due(GROUP, turn.pending_turn_id)
    assert (result.status, result.reason, result.batch) == ("discarded", "empty_timeout", None)
    assert manager.get(GROUP) is None


@pytest.mark.parametrize("independent_mention", [False, True])
def test_arrival_at_exact_deadline_cannot_append_to_or_replace_expiring_turn(
    manager, clock, independent_mention,
):
    original = manager.offer(mention(text="原文"), source="mention").turn
    clock.now = original.deadline
    newcomer = mention(2, "在期限上") if independent_mention else message(2, "在期限上")
    result = manager.offer(newcomer, source="mention" if independent_mention else None)
    assert result.status == "frozen"
    assert result.batch.task == "原文"
    assert manager.get(GROUP) is None
    assert manager.freeze_due(GROUP, original.pending_turn_id) is None


def test_empty_mention_and_media_without_text_do_not_open_a_buffer(manager):
    update = manager.offer(mention(text="", segment_types=("at", "image")), source="mention")
    assert (update.status, update.reason) == ("rejected", "empty_media")
    assert manager.get(GROUP) is None


def test_another_sender_neither_joins_nor_takes_over(manager, clock):
    original = manager.offer(mention(), source="mention").turn
    clock.now = 0.5
    ordinary = manager.offer(message(2, sender_id=301))
    explicit = manager.offer(mention(3, sender_id=301), source="mention")
    assert (ordinary.status, ordinary.reason) == ("ignored", "other_sender")
    assert (explicit.status, explicit.reason) == ("rejected", "other_sender")
    assert manager.get(GROUP) is original


@pytest.mark.parametrize(("kwargs", "reason"), [
    ({"text": " \t ", "segment_types": ("image",)}, "empty_text"),
    ({"mentions": ("301",)}, "other_mention"),
    ({"mentions": ("100", "all")}, "other_mention"),
    ({"reply_to": 101}, "untrusted_reply"),
    ({"segment_types": ("text", "reply")}, "untrusted_reply"),
    ({"reply_to": 101, "reference": registry_record(key=GroupKey("qq", "100", 400))}, "untrusted_reply"),
    ({"reply_to": 101, "reference": registry_record(message_id=900)}, "untrusted_reply"),
    ({"reference": registry_record()}, "untrusted_reply"),
])
def test_rejected_continuations_do_not_extend_or_pollute_turn(manager, clock, kwargs, reason):
    turn = manager.offer(mention(), source="mention").turn
    clock.now = 0.75
    result = manager.offer(message(2, **kwargs))
    assert (result.status, result.reason) == ("rejected", reason)
    assert result.turn is turn
    assert manager.get(GROUP) is turn


def test_same_sender_can_append_explicit_mention_and_trusted_reply(manager):
    manager.offer(mention(), source="mention")
    repeated_mention = mention(2, "再补一句")
    assert manager.offer(repeated_mention, source="mention").status == "appended"
    reference = registry_record()
    quoted = message(3, "按照此回复处理", reply_to=101, reference=reference)
    update = manager.offer(quoted)
    assert update.status == "appended"
    assert update.turn.messages[-2:] == (repeated_mention, quoted)
    assert update.turn.messages[-1].reference is reference


def test_initial_independent_mention_drops_unrelated_reference_metadata(manager):
    reference = registry_record(key=GroupKey("qq", "100", 400))
    started = manager.offer(mention(reply_to=101, reference=reference), source="mention")
    assert started.status == "created"
    assert started.turn.trigger.reference is None


def test_duplicate_empty_anchor_and_later_body_do_not_extend_wait(manager, clock):
    anchor = mention(text="")
    created = manager.offer(anchor, source="mention").turn
    clock.now = 0.5
    assert manager.offer(anchor, source="mention").reason == "duplicate_message"
    assert manager.get(GROUP) is created
    part = message(2, "正文")
    updated = manager.offer(part).turn
    clock.now = 1.0
    assert manager.offer(part).reason == "duplicate_message"
    assert manager.get(GROUP) is updated


@pytest.mark.parametrize("key", [
    GroupKey("other", GROUP.bot_id, GROUP.chat_id),
    GroupKey(GROUP.platform, "101", GROUP.chat_id),
    GroupKey(GROUP.platform, GROUP.bot_id, 201),
])
def test_scope_isolates_platform_robot_and_group(manager, key):
    first = manager.offer(mention(), source="mention").turn
    assert manager.offer(message(2, key=key)).reason == "no_pending"
    second = manager.offer(mention(key=key), source="mention").turn
    assert second.pending_turn_id != first.pending_turn_id
    assert len(manager) == 2
    assert manager.get(GROUP) is first
    assert manager.get(key) is second


def test_global_capacity_rejects_new_groups_without_displacing_existing(clock):
    manager = PendingTurnManager(MessageBufferConfig(enabled=True, max_pending_groups=1), clock=clock)
    other = GroupKey("qq", "100", 201)
    first = manager.offer(mention(), source="mention").turn
    assert manager.offer(mention(key=other), source="mention").reason == "pending_capacity"
    assert len(manager) == 1
    assert manager.get(GROUP) is first
    clock.now = first.deadline
    assert manager.freeze_due(GROUP, first.pending_turn_id).batch
    assert manager.offer(mention(key=other), source="mention").status == "created"


@pytest.mark.parametrize(("config", "text", "reason"), [
    ({"max_messages": 2}, "乙", "message_capacity"),
    ({"max_chars": 4}, "乙丙", "character_capacity"),
])
def test_reaching_capacity_freezes_complete_record_tuple(clock, config, text, reason):
    manager = PendingTurnManager(MessageBufferConfig(enabled=True, **config), clock=clock)
    manager.offer(mention(text="甲"), source="mention")
    result = manager.offer(message(2, text))
    assert result.status == "frozen"
    assert result.batch.reason == reason
    assert result.batch.task == f"甲\n{text}"
    assert manager.get(GROUP) is None


def test_initial_message_at_capacity_freezes_immediately(clock):
    manager = PendingTurnManager(MessageBufferConfig(enabled=True, max_messages=1), clock=clock)
    result = manager.offer(mention(text="初始任务"), source="mention")
    assert result.status == "frozen"
    assert result.batch.task == "初始任务"
    assert not len(manager)


def test_initial_message_overflow_does_not_leave_a_pending_turn(clock):
    manager = PendingTurnManager(MessageBufferConfig(enabled=True, max_chars=1), clock=clock)
    update = manager.offer(mention(text="过长"), source="mention")
    assert (update.status, update.reason, update.batch) == ("rejected", "character_overflow", None)
    assert manager.get(GROUP) is None


def test_truncated_initial_message_is_rejected_whole(manager):
    result = manager.offer(mention(text="截断前缀", text_truncated=True), source="mention")
    assert (result.status, result.reason, result.batch) == ("rejected", "text_truncated", None)
    assert manager.get(GROUP) is None


def test_truncated_continuation_checks_sender_and_quote_before_freezing(manager):
    first = manager.offer(mention(), source="mention").turn
    assert manager.offer(message(2, sender_id=301, text_truncated=True)).reason == "other_sender"
    assert manager.offer(message(3, reply_to=101, text_truncated=True)).reason == "untrusted_reply"
    assert manager.get(GROUP) is first

    result = manager.offer(message(4, text="截断前缀", text_truncated=True))
    assert (result.status, result.reason) == ("rejected", "text_truncated")
    assert result.batch.turn is first
    assert result.batch.task == "题目"
    assert manager.get(GROUP) is None


def test_truncated_first_body_discards_empty_turn(manager):
    manager.offer(mention(text=""), source="mention")
    result = manager.offer(message(2, text=" ", text_truncated=True))
    assert (result.status, result.reason, result.batch) == ("discarded", "text_truncated", None)
    assert manager.get(GROUP) is None


def test_overflow_rejects_whole_incoming_part_and_freezes_old_text(clock):
    manager = PendingTurnManager(MessageBufferConfig(enabled=True, max_chars=4), clock=clock)
    manager.offer(mention(text="甲乙"), source="mention")
    result = manager.offer(mention(2, "丙丁"), source="mention")
    assert (result.status, result.reason) == ("rejected", "character_overflow")
    assert result.batch.task == "甲乙"
    assert manager.get(GROUP) is None
    assert manager.offer(message(3, "事后")).reason == "no_pending"


def test_overflow_of_first_body_discards_empty_anchor(clock):
    manager = PendingTurnManager(MessageBufferConfig(enabled=True, max_chars=1), clock=clock)
    manager.offer(mention(text=""), source="mention")
    result = manager.offer(message(2, "太长"))
    assert (result.status, result.reason, result.batch) == ("discarded", "character_overflow", None)
    assert manager.get(GROUP) is None


def test_only_owner_can_cancel_and_old_callback_cannot_run_replacement(manager, clock):
    first = manager.offer(mention(), source="mention").turn
    assert manager.cancel(GROUP, 999) is None
    cancelled = manager.cancel(GROUP, first.sender_id)
    assert cancelled.status == "cancelled"
    assert cancelled.turn is first
    assert not manager.get(GROUP)
    clock.now = 0.25
    second = manager.offer(mention(2), source="mention").turn
    clock.now = 9.0
    assert manager.freeze_due(GROUP, first.pending_turn_id) is None
    assert manager.get(GROUP) is second
    assert manager.freeze_due(GROUP, second.pending_turn_id).batch.turn is second


def test_close_releases_all_waiting_records_and_refuses_new_tasks(manager, clock):
    first = manager.offer(mention(text="正文"), source="mention").turn
    other = manager.offer(mention(key=GroupKey("qq", "100", 201), text=""), source="mention").turn
    assert manager.close() == (first, other)
    assert manager.close() == ()
    assert len(manager) == 0
    assert manager.offer(mention(4), source="mention").reason == "closed"
    clock.now = 5
    assert manager.freeze_due(GROUP, first.pending_turn_id) is None


@pytest.mark.parametrize("kwargs", [{"chat_type": "private"}, {"sender_id": 100}, {"sender_id": False}])
def test_invalid_or_self_message_cannot_open_a_turn(manager, kwargs):
    result = manager.offer(mention(**kwargs), source="mention")
    assert (result.status, result.reason) == ("rejected", "invalid_message")
    assert not len(manager)
