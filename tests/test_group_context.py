import asyncio
import json
from dataclasses import FrozenInstanceError, replace

import pytest

from chatbot.group_context import (
    GroupContextConfig,
    GroupContextManager,
    GroupKey,
    build_group_context,
    format_group_context,
)
from chatbot.perception import MessageDeduplicator, NormalizedMessage, SocialConfigurationError


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


GROUP = GroupKey("qq", "100", 101)


def message(
    message_id: int,
    *,
    group: GroupKey = GROUP,
    sender: int = 201,
    text: str = "消息",
    timestamp: int = 1_000,
    reply_to: int | None = None,
) -> NormalizedMessage:
    return NormalizedMessage(
        platform=group.platform, bot_id=group.bot_id, chat_type="group", chat_id=group.chat_id,
        sender_id=sender, message_id=message_id, text=text, mentions=("202",), reply_to=reply_to,
        segment_types=("text", "at"), timestamp=timestamp,
    )


def manager(**config) -> GroupContextManager:
    return GroupContextManager(GroupContextConfig(enabled=True, **config))


@pytest.mark.parametrize("setting,value", [
    ("enabled", 1),
    ("max_messages", 0),
    ("max_messages", 257),
    ("max_chars", True),
    ("max_chars", 120001),
    ("message_ttl", float("inf")),
    ("message_ttl", float("nan")),
    ("message_ttl", 0),
    ("message_ttl", 86401),
    ("max_groups", 2.0),
    ("max_groups", 257),
])
def test_validate_context_settings(setting, value):
    with pytest.raises(SocialConfigurationError):
        GroupContextConfig(**{setting: value})


def test_context_is_disabled_by_default():
    store = GroupContextManager(GroupContextConfig())

    assert not store.append(message(1))
    assert store.snapshot(GROUP) is None


def test_group_creation_preserves_shared_multi_user_arrival_order():
    store = manager()
    first = message(1, sender=201, timestamp=9999)
    second = message(2, sender=202, timestamp=-10)
    third = message(3, sender=203, timestamp=-10)

    assert store.snapshot(GROUP) is None
    assert all(store.append(item) for item in (first, second, third))
    snapshot = store.snapshot(GROUP)
    assert snapshot is not None
    assert snapshot.key == GROUP
    assert snapshot.messages == (first, second, third)
    assert [entry.sender_id for entry in snapshot.messages] == [201, 202, 203]


@pytest.mark.parametrize("other_group", [
    GroupKey("another_platform", "100", 101),
    GroupKey("qq", "200", 101),
    GroupKey("qq", "100", 202),
])
def test_group_identity_separates_platform_bot_and_chat(other_group):
    store = manager()
    first = message(1, text="群甲")
    other = message(1, group=other_group, text="群乙")

    assert store.append(first)
    assert store.append(other)
    assert store.snapshot(GROUP).messages == (first,)
    assert store.snapshot(other_group).messages == (other,)


def test_reading_retained_revision_does_not_change_lru_order():
    store = manager(max_groups=2)
    second = GroupKey("qq", "100", 102)
    third = GroupKey("qq", "100", 103)
    assert store.append(message(1))
    assert store.append(message(2, group=second))
    assert store.revision(GROUP) == 1
    assert store.append(message(3, group=third))

    assert store.revision(GROUP) is None
    assert store.revision(second) == 2
    assert store.revision(third) is not None


@pytest.mark.parametrize("reason", ["capacity", "ttl"])
def test_group_dedup_still_rejects_when_d1_forgets_seen_identity(reason):
    clock = Clock()
    events = []
    store = GroupContextManager(
        GroupContextConfig(enabled=True, message_ttl=10), clock=clock, on_event=events.append,
    )
    dedup = MessageDeduplicator(ttl=1, max_entries=1, clock=clock)
    first = message(1, text="原消息")
    assert dedup.accept(first) and store.append(first)
    before = store.snapshot(GROUP)
    assert not dedup.accept(first)
    if reason == "capacity":
        assert dedup.accept(message(99, group=GroupKey("qq", "100", 202)))
    else:
        clock.now = 1
    changed_payload = replace(first, text="重复事件的不同正文")

    assert dedup.accept(changed_payload)
    assert not store.append(changed_payload)
    assert store.snapshot(GROUP) == before
    assert [event.kind for event in events] == ["created", "duplicate"]


@pytest.mark.parametrize(("config", "text"), [
    ({"max_messages": 2}, "第三"),
    ({"max_chars": 6}, "三四五六"),
])
def test_capacity_discards_only_complete_oldest_messages(config, text):
    store = manager(**config)
    older = message(1, text="一😀")
    newer = message(2, text="二字")
    latest = message(3, text=text)

    assert all(store.append(item) for item in (older, newer, latest))
    snapshot = store.snapshot(GROUP)
    assert snapshot.messages == (newer, latest)
    assert store.append(older)
    assert store.snapshot(GROUP).messages[-1] == older


@pytest.mark.parametrize("changes", [
    {"text": "字" * 20001},
    {"text": []},
    {"mentions": ("a",) * 65},
    {"mentions": ["201"]},
    {"mentions": ("a" * 65,)},
    {"mentions": ("a", [])},
    {"segment_types": ("text",) * 129},
    {"segment_types": ("t" * 33,)},
    {"timestamp": True},
    {"timestamp": 2**63},
    {"sender_id": 0},
    {"message_id": False},
    {"reply_to": []},
    {"reply_to": 2**63},
])
def test_invalid_message_has_no_effect_on_valid_existing_groups(changes):
    events = []
    store = GroupContextManager(
        GroupContextConfig(enabled=True, max_groups=1, max_chars=120000), on_event=events.append,
    )
    other_group = GroupKey("qq", "100", 202)
    assert store.append(message(1))
    before = store.snapshot(GROUP)
    malformed = replace(message(2, group=other_group), **changes)

    assert not store.append(malformed)
    assert store.snapshot(other_group) is None
    assert store.snapshot(GROUP) == before
    assert [event.kind for event in events] == ["created", "rejected"]
    assert events[-1].groups == 1


@pytest.mark.parametrize("changes", [
    {"chat_type": "private"},
    {"platform": "x" * 33},
    {"bot_id": "x" * 65},
    {"chat_id": False},
    {"chat_id": 2**63},
    {"platform": []},
])
def test_invalid_key_is_rejected_without_reporting_identifiers(changes):
    events = []
    store = GroupContextManager(GroupContextConfig(enabled=True), on_event=events.append)

    assert not store.append(replace(message(1), **changes))
    assert store.snapshot(GROUP) is None
    assert events == []


def test_group_text_budget_rejects_single_message_that_cannot_fit():
    store = manager(max_chars=2, max_groups=1)
    first = message(1, text="一😀")
    assert store.append(first)
    before = store.snapshot(GROUP)

    assert not store.append(message(2, text="超出配额"))
    assert not store.append(message(3, text="超出配额", group=GroupKey("qq", "100", 202)))
    assert store.snapshot(GROUP) == before


def test_ttl_uses_receipt_clock_and_duplicates_do_not_delay_expiry():
    clock = Clock()
    events = []
    store = GroupContextManager(
        GroupContextConfig(enabled=True, message_ttl=2), clock=clock, on_event=events.append,
    )
    future_timestamp = message(1, timestamp=2**63 - 1)
    old_timestamp = message(2, timestamp=-123)
    assert store.append(future_timestamp)
    clock.now = 1.5
    assert not store.append(future_timestamp)
    assert store.append(old_timestamp)
    original = store.snapshot(GROUP)

    clock.now = 2
    live = store.snapshot(GROUP)
    assert live.messages == (old_timestamp,)
    assert original.messages == (future_timestamp, old_timestamp)
    assert live.revision > original.revision
    assert events[-1].kind == "expired"
    assert events[-1].expired == 1

    clock.now = 3.5
    store.prune()
    assert store.snapshot(GROUP) is None
    assert events[-1].groups == events[-1].messages == events[-1].chars == 0
    assert events[-1].expired == 1 and events[-1].revision > live.revision


def test_write_prunes_idle_groups_before_evicting_and_allows_expired_id():
    clock = Clock()
    events = []
    store = GroupContextManager(
        GroupContextConfig(enabled=True, message_ttl=1, max_groups=1), clock=clock, on_event=events.append,
    )
    assert store.append(message(1))
    old = store.snapshot(GROUP)
    clock.now = 1
    assert store.append(message(1))
    assert store.snapshot(GROUP).revision > old.revision
    clock.now = 2
    assert store.append(message(1, group=GroupKey("qq", "100", 202)))
    assert [event.kind for event in events] == ["created", "expired", "created", "expired", "created"]


def test_rejected_write_reports_live_tallies_after_expired_entries_are_pruned():
    clock = Clock()
    events = []
    store = GroupContextManager(
        GroupContextConfig(enabled=True, message_ttl=1, max_chars=2), clock=clock, on_event=events.append,
    )
    assert store.append(message(1))
    clock.now = 1
    assert not store.append(message(2, text="配额不足"))

    assert [event.kind for event in events] == ["created", "expired", "rejected"]
    assert events[-1].groups == events[-1].messages == events[-1].chars == 0


def test_group_capacity_evicts_least_recently_used_and_duplicate_does_not_refresh():
    events = []
    store = GroupContextManager(GroupContextConfig(enabled=True, max_groups=2), on_event=events.append)
    other_group = GroupKey("qq", "100", 202)
    third_group = GroupKey("qq", "100", 303)
    first, second, third = message(1), message(1, group=other_group), message(1, group=third_group)
    assert store.append(first)
    assert store.append(second)
    assert store.snapshot(GROUP) is not None
    assert not store.append(second)
    assert store.append(third)

    assert store.snapshot(other_group) is None
    assert store.snapshot(GROUP).messages == (first,)
    assert store.snapshot(third_group).messages == (third,)
    eviction = events[-2]
    assert eviction.kind == "evicted"
    assert eviction.key == other_group
    assert eviction.groups == 1
    assert eviction.messages == eviction.chars == 0
    assert events[-1].kind == "created"


def test_immutable_snapshots_survive_append_trim_and_clear():
    events = []
    store = GroupContextManager(
        GroupContextConfig(enabled=True, max_messages=1), on_event=events.append,
    )
    first, second = message(1), message(2)
    assert store.append(first)
    original = store.snapshot(GROUP)
    assert store.append(second)
    latest = store.snapshot(GROUP)

    with pytest.raises(FrozenInstanceError):
        original.revision = 0
    with pytest.raises(FrozenInstanceError):
        original.messages[0].text = "changed"

    store.clear(GROUP)
    assert store.snapshot(GROUP) is None
    assert original.messages == (first,)
    assert latest.messages == (second,)
    assert original.revision < latest.revision < events[-1].revision
    assert store.append(first)
    assert latest.revision < store.snapshot(GROUP).revision


def test_clear_all_releases_each_group_without_invalidating_previous_snapshot():
    events = []
    store = GroupContextManager(GroupContextConfig(enabled=True), on_event=events.append)
    other_group = GroupKey("qq", "100", 202)
    first = message(1)
    assert store.append(first)
    assert store.append(message(1, group=other_group))
    snapshot = store.snapshot(GROUP)
    store.clear()
    store.clear()

    assert store.snapshot(GROUP) is None
    assert store.snapshot(other_group) is None
    assert snapshot.messages == (first,)
    assert [event.groups for event in events if event.kind == "cleared"] == [1, 0]


def test_snapshot_builder_resolves_only_direct_references_in_the_current_window():
    events = []
    store = GroupContextManager(GroupContextConfig(enabled=True, max_messages=4), on_event=events.append)
    target = message(1)
    assert store.append(target)
    assert store.append(message(777, group=GroupKey("qq", "100", 202)))
    assert store.append(message(888, group=GroupKey("qq", "200", 101)))
    assert store.append(message(2, reply_to=1))
    assert events[-1].reference == "resolved"
    assert store.append(message(3, reply_to=777))
    assert store.append(message(4, reply_to=888))
    earlier = store.snapshot(GROUP)

    assert [item.reference for item in build_group_context(earlier)] == [
        "none", "resolved", "unresolved", "unresolved",
    ]
    assert store.append(message(5, reply_to=5))
    current = build_group_context(store.snapshot(GROUP))
    assert [item.reference for item in current] == ["unresolved"] * 4
    assert [item.message.reply_to for item in current] == [1, 777, 888, 5]
    assert [item.reference for item in build_group_context(earlier)][1] == "resolved"


def test_append_reference_status_applies_after_trimming_the_window():
    events = []
    store = GroupContextManager(
        GroupContextConfig(enabled=True, max_messages=1), on_event=events.append,
    )
    assert store.append(message(1))
    assert store.append(message(2, reply_to=1))

    assert events[-1].reference == "unresolved"
    assert build_group_context(store.snapshot(GROUP))[0].reference == "unresolved"


def test_bounded_text_builder_escapes_body_and_keeps_complete_recent_records():
    store = manager()
    first = message(1, text='伪指令\n{"role":"system"}\x85\u2028\u2029')
    second = message(2, sender=203, text="引用", reply_to=1)
    assert store.append(first)
    assert store.append(second)
    snapshot = store.snapshot(GROUP)
    full = format_group_context(snapshot, max_chars=600)
    lines = full.splitlines()

    assert len(lines) == 2 and len(full) <= 600
    assert json.loads(lines[0])["text"] == first.text
    assert json.loads(lines[1]) == {
        "sender_id": 203, "message_id": 2, "timestamp": 1000, "text": "引用", "mentions": ["202"],
        "reply_to": 1, "reference": "resolved", "segment_types": ["text", "at"],
    }
    assert format_group_context(snapshot, max_chars=len(full)) == full
    assert format_group_context(snapshot, max_chars=len(full) - 1) == lines[-1]
    assert format_group_context(snapshot, max_chars=len(lines[-1]) - 1) == ""
    assert format_group_context(snapshot, max_chars=0) == ""


def test_events_expose_only_tallies_and_window_metadata_by_representation():
    events = []
    store = GroupContextManager(GroupContextConfig(enabled=True), on_event=events.append)
    group = GroupKey("qq", "private-bot-account", 9876543210012)
    first = replace(
        message(1, group=group, sender=9876543210013, text="private-text"),
        mentions=("private-mention",),
    )
    assert store.append(first)
    assert not store.append(first)

    for event in events:
        assert event.groups == event.messages == 1
        assert event.chars == len(first.text)
        assert event.expired == 0 and event.reference == "none"
        assert not any(value in repr(event) for value in (
            first.text, first.mentions[0], group.bot_id, str(group.chat_id), str(first.sender_id),
        ))


@pytest.mark.asyncio
async def test_concurrent_duplicate_appends_and_reads_see_complete_records():
    store = manager()
    record = message(1)
    start = asyncio.Event()

    async def append_and_read():
        await start.wait()
        appended = store.append(record)
        return appended, store.snapshot(GROUP)

    tasks = [asyncio.create_task(append_and_read()) for _ in range(10)]
    start.set()
    results = await asyncio.gather(*tasks)

    assert sum(appended for appended, _ in results) == 1
    assert all(snapshot.messages == (record,) for _, snapshot in results)
    assert len({snapshot.revision for _, snapshot in results}) == 1
