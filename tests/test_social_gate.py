from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, fields, replace
from threading import Barrier

import pytest

from chatbot.group_context import GroupKey
from chatbot.perception import NormalizedMessage, SocialConfigurationError
from chatbot.social_gate import SocialCandidate, SocialGate, SocialGateConfig


GROUP = GroupKey("qq", "100", 200)
OTHER_GROUP = GroupKey("qq", "100", 201)
REQUEST = "谁能帮我核对这份本地测试资料？"


class FakeClock:
    now = 0.0

    def __call__(self):
        return self.now


def message(message_id=1, text=REQUEST, *, key=GROUP, **changes):
    return replace(
        NormalizedMessage(
            key.platform, key.bot_id, "group", key.chat_id, 300, message_id,
            text, (), None, ("text",), 1_700_000_000,
        ),
        **changes,
    )


def evaluate(gate, candidate=None, **changes):
    options = {"locally_authorized": True, "context_revision": 1, **changes}
    return gate.evaluate(candidate if candidate is not None else message(), **options)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def config():
    return SocialGateConfig(enabled=True, group_allowlist=frozenset({GROUP.chat_id, OTHER_GROUP.chat_id}))


def test_gate_defaults_disabled_and_empty_allowlist_denies(clock):
    default = SocialGateConfig.from_settings({})
    assert default == SocialGateConfig()
    assert not default.enabled and not default.group_allowlist
    assert (default.cooldown_seconds, default.max_per_group_hour, default.max_global_hour, default.max_tracked_groups) == (
        30, 10, 60, 64,
    )
    assert evaluate(SocialGate(default, clock=clock)).reason == "disabled"
    assert evaluate(SocialGate(replace(default, enabled=True), clock=clock)).reason == "unauthorized"


def test_gate_parses_valid_bundle():
    config = SocialGateConfig.from_settings({
        "SOCIAL_GATE_ENABLED": "yes",
        "SOCIAL_GATE_GROUP_ALLOWLIST": "200, 201",
        "SOCIAL_GATE_COOLDOWN_SECONDS": "1.5",
        "SOCIAL_GATE_MAX_PER_GROUP_HOUR": "6",
        "SOCIAL_GATE_MAX_GLOBAL_HOUR": "12",
        "SOCIAL_GATE_MAX_TRACKED_GROUPS": "4",
    })
    assert config == SocialGateConfig(True, frozenset({200, 201}), 1.5, 6, 12, 4)


@pytest.mark.parametrize(("name", "value"), [
    ("ENABLED", "bad-private-value"),
    ("GROUP_ALLOWLIST", "200,bad-private-value"),
    ("GROUP_ALLOWLIST", "200,0"),
    ("COOLDOWN_SECONDS", "0"),
    ("COOLDOWN_SECONDS", "3601"),
    ("COOLDOWN_SECONDS", "nan"),
    ("COOLDOWN_SECONDS", "inf"),
    ("MAX_PER_GROUP_HOUR", "0"),
    ("MAX_PER_GROUP_HOUR", "1001"),
    ("MAX_GLOBAL_HOUR", "10001"),
    ("MAX_GLOBAL_HOUR", "1.5"),
    ("MAX_TRACKED_GROUPS", "257"),
])
def test_gate_rejects_invalid_bundle_without_raw_value(name, value):
    with pytest.raises(SocialConfigurationError, match=f"SOCIAL_GATE_{name}") as error:
        SocialGateConfig.from_settings({f"SOCIAL_GATE_{name}": value})
    assert "bad-private-value" not in str(error.value)


@pytest.mark.parametrize("changes", [
    {"enabled": 1},
    {"group_allowlist": {200}},
    {"group_allowlist": frozenset({True})},
    {"cooldown_seconds": True},
    {"max_per_group_hour": True},
    {"max_global_hour": True},
    {"max_tracked_groups": True},
])
def test_gate_rejects_invalid_direct_settings(changes):
    with pytest.raises(SocialConfigurationError):
        SocialGateConfig(**changes)


def test_gate_requires_both_permissions(config, clock):
    gate = SocialGate(config, clock=clock)
    assert evaluate(gate, locally_authorized=False).reason == "unauthorized"
    assert evaluate(gate, message(key=GroupKey("qq", "100", 202))).reason == "unauthorized"
    assert evaluate(gate).global_used == 1


@pytest.mark.parametrize(("text", "rule"), [
    (" 有没有人知道图书馆几点关门？ ", "open_knowledge"),
    ("有人知道这个错误怎么处理？", "open_knowledge"),
    ("有谁知道最近的地铁站在哪里？", "open_knowledge"),
    ("谁能帮我核对这份清单？", "open_help"),
    ("有没有人能帮我看看打印机设置", "open_help"),
    ("有谁能帮我看看\n这个测试结果", "open_help"),
    ("有人会修理自行车吗？", "open_skill"),
    ("有没有人会修自行车吗 ?", "open_skill"),
])
def test_gate_matches_anchored_open_requests(config, clock, text, rule):
    decision = evaluate(SocialGate(config, clock=clock), message(text=text, segment_types=("text", "text")))
    assert decision.accepted and decision.reason == "accepted"
    assert decision.rule == decision.candidate.rule == rule
    assert decision.group_used == decision.global_used == decision.tracked_groups == 1
    assert decision.cooldown_remaining == config.cooldown_seconds


@pytest.mark.parametrize("text", [
    "", "好的。", "？", "怎么修自行车？", "大家晚上好", "有没有人知道？", "谁能帮我啊？", "谁能帮我哈哈哈？",
    "有人会吗？", "有人会修理自行车", "小王，谁能帮我核对这份资料？", "你知不知道怎么核对这份资料？",
    "有人知道了结果", "有人知道这个消息，已经转发了", "有人知道这个错误怎么处理",
    "转发一下：有没有人知道如何处理这个错误？", "有没有人知道 @老王 怎么回事？",
    "谁能帮我看下 [CQ:at,qq=100] 这件事？",
])
def test_gate_rejects_chitchat_directed_chat_and_weak_signals(config, clock, text):
    decision = evaluate(SocialGate(config, clock=clock), message(text=text))
    assert decision.reason == "not_candidate"
    assert not decision.accepted and decision.rule is None and decision.candidate is None
    assert decision.global_used == decision.tracked_groups == 0


@pytest.mark.parametrize("changes", [
    {"mentions": ("100",)}, {"mentions": ("301",)}, {"mentions": ("all",)}, {"segment_types": ("at", "text")},
    {"reply_to": 99}, {"segment_types": ("reply", "text")}, {"text": "/agent 任务"}, {"text": "  /dice"},
])
def test_gate_keeps_explicit_paths_out_of_candidate_flow(config, clock, changes):
    assert evaluate(SocialGate(config, clock=clock), message(**changes), pending_task=True).reason == "explicit_task"


@pytest.mark.parametrize("segments", [(), ("image",), ("record",), ("text", "image"), ("unknown", "text")])
def test_gate_requires_text_segments(config, clock, segments):
    assert evaluate(SocialGate(config, clock=clock), message(segment_types=segments)).reason == "not_candidate"


@pytest.mark.parametrize("changes", [
    {"sender_id": 100}, {"sender_id": -1}, {"chat_type": "private"}, {"chat_id": 0}, {"platform": ""},
    {"bot_id": ""}, {"message_id": True}, {"text": None}, {"mentions": None}, {"segment_types": "text"},
])
def test_gate_rejects_invalid_or_self_messages(config, clock, changes):
    assert evaluate(SocialGate(config, clock=clock), message(**changes)).reason == "invalid_message"


@pytest.mark.parametrize("revision", [0, -1, True, None])
def test_gate_requires_valid_context_revision(config, clock, revision):
    assert evaluate(SocialGate(config, clock=clock), context_revision=revision).reason == "invalid_message"


def test_pending_and_busy_explicit_tasks_take_priority_without_consuming_quota(config, clock):
    gate = SocialGate(config, clock=clock)
    pending = evaluate(gate, pending_task=True, agent_busy=True)
    busy = evaluate(gate, agent_busy=True)
    assert (pending.reason, busy.reason) == ("pending_task", "agent_busy")
    assert pending.rule == busy.rule == "open_help"
    assert pending.global_used == busy.global_used == busy.tracked_groups == 0
    assert evaluate(gate).accepted


def test_cooldown_rejects_without_extending_and_uses_monotonic_time(config, clock):
    clock.now = 100
    gate = SocialGate(config, clock=clock)
    assert evaluate(gate).accepted
    clock.now = 112
    rejected = evaluate(gate, message(2, timestamp=2_000_000_000))
    assert rejected.reason == "cooldown" and rejected.cooldown_remaining == 18 and rejected.global_used == 1
    clock.now = 129.5
    assert evaluate(gate, message(3)).cooldown_remaining == 0.5
    clock.now = 130
    assert evaluate(gate, message(4, timestamp=1)).accepted


def test_duplicate_admission_stays_protected_after_cooldown(config, clock):
    gate = SocialGate(config, clock=clock)
    assert evaluate(gate).accepted
    assert evaluate(gate).reason == "duplicate"
    clock.now = 3000
    duplicate = evaluate(gate)
    assert duplicate.reason == "duplicate" and duplicate.group_used == duplicate.global_used == 1
    assert duplicate.cooldown_remaining == 0
    assert evaluate(gate, message(2)).global_used == 2


@pytest.mark.parametrize("scope", [OTHER_GROUP, GroupKey("qq", "101", 200), GroupKey("other", "100", 200)])
def test_duplicate_and_cooldown_are_isolated_across_group_bot_and_platform(config, clock, scope):
    gate = SocialGate(config, clock=clock)
    assert evaluate(gate).accepted
    second = evaluate(gate, message(key=scope))
    assert second.accepted
    assert (second.group_used, second.global_used, second.tracked_groups) == (1, 2, 2)


def test_group_rate_limit_uses_rolling_window_and_exact_expiry(config, clock):
    gate = SocialGate(replace(config, cooldown_seconds=1, max_per_group_hour=2), clock=clock)
    assert evaluate(gate).accepted
    clock.now = 50
    assert evaluate(gate, message(2)).group_used == 2
    clock.now = 3599.75
    assert evaluate(gate, message(3)).reason == "group_rate_limited"
    clock.now = 3600
    assert evaluate(gate, message(3)).group_used == 2
    assert evaluate(gate, message(1)).reason == "cooldown"
    clock.now = 3601
    assert evaluate(gate, message(1)).reason == "group_rate_limited"
    clock.now = 3650
    assert evaluate(gate, message(1)).accepted


def test_global_rate_limit_spans_other_groups_and_accounts(config, clock):
    gate = SocialGate(replace(config, cooldown_seconds=1, max_global_hour=2), clock=clock)
    assert evaluate(gate).accepted
    clock.now = 10
    assert evaluate(gate, message(key=OTHER_GROUP)).accepted
    other_bot = message(key=GroupKey("qq", "222", GROUP.chat_id))
    clock.now = 3599
    rejected = evaluate(gate, other_bot)
    assert rejected.reason == "global_rate_limited" and rejected.group_used == 0
    assert (rejected.global_used, rejected.tracked_groups) == (2, 2)
    clock.now = 3600
    accepted = evaluate(gate, other_bot)
    assert accepted.accepted and accepted.global_used == accepted.tracked_groups == 2


def test_capacity_does_not_evict_live_quota_and_prune_reclaims_empty_groups(config, clock):
    gate = SocialGate(replace(config, cooldown_seconds=1, max_per_group_hour=1, max_tracked_groups=1), clock=clock)
    assert evaluate(gate).accepted
    clock.now = 3599
    gate.prune()
    denied = evaluate(gate, message(key=OTHER_GROUP))
    assert denied.reason == "capacity_exceeded" and denied.tracked_groups == denied.global_used == 1
    assert evaluate(gate, message(2)).reason == "group_rate_limited"
    assert evaluate(gate).reason == "duplicate"
    clock.now = 3600
    gate.prune()
    assert evaluate(gate, message(key=OTHER_GROUP)).accepted
    assert evaluate(gate).reason == "capacity_exceeded"


def test_candidate_is_immutable_metadata_and_gate_clear_releases_state(config, clock):
    gate = SocialGate(config, clock=clock)
    clock.now = 50
    result = evaluate(gate, message(-50), context_revision=7)
    assert result.candidate == SocialCandidate(GROUP, -50, "open_help", 7, 50)
    assert {item.name for item in fields(result.candidate)} == {
        "key", "message_id", "rule", "context_revision", "created_at",
    }
    assert REQUEST not in repr(result) and repr(GROUP) not in repr(result) and "-50" not in repr(result)
    with pytest.raises(FrozenInstanceError):
        result.reason = "duplicate"
    with pytest.raises(FrozenInstanceError):
        result.candidate.created_at = 200
    gate.clear()
    assert evaluate(gate, message(-50)).accepted


@pytest.mark.parametrize("different_groups", [False, True])
def test_concurrent_events_reserve_one_shared_budget_atomically(config, clock, different_groups):
    workers = 8
    barrier = Barrier(workers, timeout=3)
    gate = SocialGate(replace(config, max_global_hour=1), clock=clock)

    def send(i):
        key = GroupKey("qq", str(i + 100), GROUP.chat_id) if different_groups else GROUP
        barrier.wait()
        return evaluate(gate, message(key=key))

    with ThreadPoolExecutor(max_workers=workers) as executor:
        decisions = tuple(executor.map(send, range(workers)))
    assert sum(result.accepted for result in decisions) == 1
    assert all(result.global_used == result.tracked_groups == 1 for result in decisions)
    denied_reason = "global_rate_limited" if different_groups else "duplicate"
    assert all(result.reason == denied_reason for result in decisions if not result.accepted)
