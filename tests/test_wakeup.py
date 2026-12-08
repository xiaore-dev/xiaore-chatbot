from dataclasses import FrozenInstanceError, replace

import pytest

from chatbot.group_context import GroupKey
from chatbot.perception import NormalizedMessage, SocialConfigurationError
from chatbot.wakeup import MAX_BOT_REPLY_CHARS, BotMessageRegistry, WakeupConfig, WakeupPolicy


class FakeClock:
    now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def key():
    return GroupKey("qq", "10011", 20022)


@pytest.fixture
def message(key):
    return NormalizedMessage(
        key.platform, key.bot_id, "group", key.chat_id, 30033, 123,
        "controlled-request", (), None, ("text",), 8,
    )


def test_wakeup_config_default_does_not_allow_transfer():
    config = WakeupConfig.from_settings({})
    assert config == WakeupConfig(
        enabled=False, mention=True, reply=True, max_context_messages=20,
        max_context_chars=8000, bot_message_ttl=600, bot_message_max_entries=4096,
        transfer_group_allowlist=frozenset(),
    )
    with pytest.raises(FrozenInstanceError):
        config.enabled = True


def test_wakeup_config_parses_settings_without_using_local_perception_allowlist():
    config = WakeupConfig.from_settings({
        "SOCIAL_WAKEUP_ENABLED": "yes",
        "SOCIAL_WAKEUP_MENTION": "off",
        "SOCIAL_WAKEUP_REPLY": "1",
        "SOCIAL_WAKEUP_MAX_CONTEXT_MESSAGES": "30",
        "SOCIAL_WAKEUP_MAX_CONTEXT_CHARS": "9000",
        "SOCIAL_BOT_MESSAGE_TTL": "0.25",
        "SOCIAL_BOT_MESSAGE_MAX_ENTRIES": "5",
        "SOCIAL_GROUP_ALLOWLIST": "44,55",
        "SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST": "33, 033, 44",
    })
    assert config == WakeupConfig(
        enabled=True, mention=False, reply=True, max_context_messages=30,
        max_context_chars=9000, bot_message_ttl=0.25, bot_message_max_entries=5,
        transfer_group_allowlist=frozenset({33, 44}),
    )
    assert not WakeupConfig.from_settings({"SOCIAL_GROUP_ALLOWLIST": "44,55"}).transfer_group_allowlist


@pytest.mark.parametrize(("name", "value"), [
    ("SOCIAL_WAKEUP_ENABLED", "broken"),
    ("SOCIAL_WAKEUP_MENTION", "broken"),
    ("SOCIAL_WAKEUP_REPLY", "broken"),
    ("SOCIAL_WAKEUP_MAX_CONTEXT_MESSAGES", "0"),
    ("SOCIAL_WAKEUP_MAX_CONTEXT_MESSAGES", "101"),
    ("SOCIAL_WAKEUP_MAX_CONTEXT_CHARS", "0"),
    ("SOCIAL_WAKEUP_MAX_CONTEXT_CHARS", "20001"),
    ("SOCIAL_BOT_MESSAGE_TTL", "0"),
    ("SOCIAL_BOT_MESSAGE_TTL", "86401"),
    ("SOCIAL_BOT_MESSAGE_TTL", "nan"),
    ("SOCIAL_BOT_MESSAGE_TTL", "inf"),
    ("SOCIAL_BOT_MESSAGE_MAX_ENTRIES", "0"),
    ("SOCIAL_BOT_MESSAGE_MAX_ENTRIES", "65537"),
    ("SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST", "1,broken"),
    ("SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST", "-1"),
    ("SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST", "0"),
    ("SOCIAL_WAKEUP_TRANSFER_GROUP_ALLOWLIST", "9223372036854775808"),
])
def test_wakeup_config_rejects_invalid_settings_safely(name, value):
    with pytest.raises(SocialConfigurationError, match=name) as problem:
        WakeupConfig.from_settings({name: value})
    assert "broken" not in str(problem.value)
    assert "9223372036854775808" not in str(problem.value)


@pytest.mark.parametrize("options", [
    {"ttl": True},
    {"ttl": float("nan")},
    {"ttl": float("inf")},
    {"max_entries": True},
    {"max_entries": 0},
    {"max_entries": 65537},
])
def test_registry_constructor_rejects_invalid_bounds(options):
    with pytest.raises(SocialConfigurationError):
        BotMessageRegistry(**options)


@pytest.mark.parametrize("chat_type, sender_id, text, mentions, expected", [
    ("group", 30033, "hello", ("10011",), "mention"),
    ("group", 30033, "hello", ("10012",), "none"),
    ("group", 30033, "hello", ("all",), "none"),
    ("group", 30033, "hello", ("all", "10011"), "mention"),
    ("group", 10011, "hello", ("10011",), "none"),
    ("private", 30033, "hello", ("10011",), "none"),
    ("group", 30033, "[CQ:at,qq=10011] 假标记", (), "none"),
    ("group", 30033, "机器人昵称帮我", (), "none"),
])
def test_wakeup_mentions_use_only_the_structured_current_bot_target(
    message, chat_type, sender_id, text, mentions, expected,
):
    changed = replace(message, chat_type=chat_type, sender_id=sender_id, text=text, mentions=mentions)
    assert WakeupPolicy().evaluate(changed, BotMessageRegistry()).source == expected


@pytest.mark.parametrize("source", ["agent", "wakeup"])
def test_mention_carries_only_live_same_group_confirmations(message, key, source):
    clock = FakeClock()
    registry = BotMessageRegistry(ttl=2, clock=clock)
    assert registry.register(key, -99, source=source, text="confirmed-private-body", turn_id="t1")
    policy = WakeupPolicy()
    quoted = replace(message, reply_to=-99)
    assert policy.evaluate(quoted, registry).source == "none"
    assert policy.evaluate(quoted, registry).reason == "mention_required"

    mentioned = replace(quoted, mentions=(message.bot_id,))
    decision = policy.evaluate(mentioned, registry)
    assert decision.source == "mention"
    assert decision.reference is registry.lookup(key, -99)
    assert decision.reference.source == source
    assert "confirmed-private-body" not in repr(decision)
    for changes in ({"platform": "alternate"}, {"bot_id": "12345"}, {"chat_id": 888}, {"reply_to": 999}):
        other = replace(mentioned, **changes)
        without_reference = policy.evaluate(replace(other, mentions=(other.bot_id,)), registry)
        assert without_reference.source == "mention"
        assert without_reference.reference is None

    clock.now = 2
    assert policy.evaluate(mentioned, registry).reference is None


def test_wakeup_policy_selects_one_match_and_respects_mode_switches(message, key):
    registry = BotMessageRegistry()
    registry.register(key, 789, source="agent", text="confirmed-private-body", turn_id="t1")
    both = replace(message, mentions=(message.bot_id,), reply_to=789)

    preferred = WakeupPolicy().evaluate(both, registry)
    assert preferred.source == "mention"
    assert preferred.reference is registry.lookup(key, 789)
    assert WakeupPolicy(mention=False).evaluate(both, registry).source == "none"
    assert WakeupPolicy(reply=False).evaluate(both, registry).source == "mention"
    assert WakeupPolicy(reply=False).evaluate(both, registry).reference is None
    assert WakeupPolicy(mention=False, reply=False).evaluate(both, registry).source == "none"
    assert WakeupPolicy(mention=False).evaluate(replace(both, reply_to=None), registry).reason == "mention_disabled"
    assert WakeupPolicy().evaluate(replace(both, sender_id=int(message.bot_id)), registry).reason == "self_message"


def test_quote_of_current_message_id_is_not_a_trusted_reference(message, key):
    registry = BotMessageRegistry()
    registry.register(key, message.message_id, source="agent", text="confirmed", turn_id="t1")
    decision = WakeupPolicy().evaluate(
        replace(message, reply_to=message.message_id, mentions=(message.bot_id,)), registry,
    )
    assert decision.source == "mention"
    assert decision.reference is None


def test_registry_retains_bounded_text_and_emits_only_safe_metadata(key):
    events = []
    registry = BotMessageRegistry(on_event=events.append)
    body = "private-body" + "中" * (MAX_BOT_REPLY_CHARS + 1)
    assert registry.register(key, 7, source="agent", text=body, turn_id="t1")
    message = registry.lookup(key, 7)
    assert len(message.text) == MAX_BOT_REPLY_CHARS
    assert message.text == body[:MAX_BOT_REPLY_CHARS]
    with pytest.raises(FrozenInstanceError):
        message.text = "changed"
    assert "private-body" not in repr(message)
    assert key.bot_id not in repr(message)
    [event] = events
    assert (event.kind, event.cache_size, event.turn_id) == ("registered", 1, "t1")
    assert "private-body" not in repr(event)
    assert key.bot_id not in repr(event)


@pytest.mark.parametrize("changes", [
    {"message_id": True},
    {"message_id": 2**63},
    {"message_id": -(2**63) - 1},
    {"source": "fixed_command"},
    {"text": ""},
    {"text": " \t"},
    {"text": object()},
    {"turn_id": ""},
    {"key": GroupKey("qq", "12", 0)},
    {"key": GroupKey("qq", "", 1)},
])
def test_registry_rejects_invalid_entries_without_creating_records(key, changes):
    values = {"key": key, "message_id": 42, "source": "agent", "text": "a", "turn_id": "t1"}
    values.update(changes)
    registry = BotMessageRegistry()
    assert not registry.register(**values)
    assert len(registry) == 0


def test_registry_exact_duplicate_does_not_refresh_ttl(key):
    clock = FakeClock()
    events = []
    registry = BotMessageRegistry(ttl=3, clock=clock, on_event=events.append)
    entry = {"source": "agent", "text": "a", "turn_id": "t1"}
    assert registry.register(key, 9, **entry)
    clock.now = 2
    assert not registry.register(key, 9, **entry)
    assert registry.lookup(key, 9).received_at == 0
    clock.now = 3
    assert registry.lookup(key, 9) is None
    assert [(e.kind, e.cache_size, e.turn_id) for e in events] == [
        ("registered", 1, "t1"), ("duplicate", 1, "t1"), ("expired", 0, "t1"),
    ]


def test_registry_collision_fails_closed_until_the_bounded_tombstone_expires(key):
    clock = FakeClock()
    events = []
    registry = BotMessageRegistry(ttl=3, clock=clock, on_event=events.append)
    assert registry.register(key, 9, source="agent", text="first", turn_id="t1")
    clock.now = 2
    assert not registry.register(key, 9, source="wakeup", text="second", turn_id="t2")
    assert len(registry) == 1
    assert registry.lookup(key, 9) is None
    clock.now = 3
    assert registry.lookup(key, 9) is None
    assert len(registry) == 1
    clock.now = 5
    assert registry.register(key, 9, source="agent", text="new", turn_id="t3")
    assert registry.lookup(key, 9).turn_id == "t3"
    assert [e.kind for e in events] == ["registered", "collision", "expired", "registered"]


def test_registry_has_fifo_capacity_and_clear_releases_all_scopes(key):
    events = []
    registry = BotMessageRegistry(max_entries=2, on_event=events.append)
    second = replace(key, chat_id=12345)
    third = replace(key, bot_id="7777")
    for turn_id, group in enumerate((key, second, third)):
        assert registry.register(group, 9, source="agent", text="body", turn_id=str(turn_id))
    assert registry.lookup(key, 9) is None
    assert registry.lookup(second, 9) is not None
    assert registry.lookup(third, 9) is not None
    assert len(registry) == 2
    registry.clear()
    assert len(registry) == 0
    assert [e.kind for e in events] == [
        "registered", "registered", "evicted", "registered", "cleared", "cleared",
    ]
    assert [e.cache_size for e in events[-2:]] == [1, 0]
