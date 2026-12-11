from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from chatbot.action_gate import ActionGate, ActiveConfig, ConversationActiveConfig
from chatbot.conversation_decision import ConversationDecision, ConversationDecisionReason
from chatbot.group_context import GroupKey
from chatbot.observation_runtime import ObservationCandidate
from chatbot.perception import SocialConfigurationError
from chatbot.social_budget import HourlyLimit, SendBudget
from chatbot.social_decision import DecisionAction, DecisionReason, SocialDecision
from chatbot.social_gate import SocialCandidate


GROUP = GroupKey("qq", "100", 200)
ANOTHER = GroupKey("qq", "100", 201)
RESPOND = SocialDecision(DecisionAction.RESPOND, DecisionReason.UNANSWERED)


class FakeClock:
    now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def config():
    return ActiveConfig(group_allowlist=frozenset({GROUP.chat_id, ANOTHER.chat_id}))


def candidate(clock, message_id=1, key=GROUP):
    return SocialCandidate(key, message_id, "open_help", 1, clock())


def evaluate(gate, item, decision=RESPOND, **options):
    return gate.evaluate(item, decision, **{"active": True, "authorized": True, **options})


@pytest.mark.parametrize("hard_wins", [False, True])
def test_concurrent_final_send_checks_share_existing_ledger(clock, hard_wins):
    groups = frozenset({GROUP.chat_id, ANOTHER.chat_id})
    gate = ActionGate(
        ActiveConfig(group_allowlist=groups, max_global_hour=1 if hard_wins else 10), clock=clock,
        conversation_active=ConversationActiveConfig(True, groups, groups),
    )
    decision = ConversationDecision(DecisionAction.RESPOND, ConversationDecisionReason.CASUAL_PARTICIPATION, ("m1",))
    soft = SendBudget(HourlyLimit(10, 10 if hard_wins else 1), 0, 0)
    options = dict(trigger_labels=frozenset({"m1"}), decided_at=0.0, active=True, authorized=True, soft_budget=soft)
    admissions = [
        gate.begin_conversation(ObservationCandidate(str(i), group, (i,), 1, 1, 0, 0), active=True, authorized=True)
        for i, group in enumerate((GROUP, ANOTHER), 1)
    ]
    for admission in admissions:
        assert gate.evaluate_conversation(admission, decision, **options).allowed

    sync = Barrier(2)

    def reserve(admission):
        sync.wait(timeout=2)
        return gate.evaluate_conversation(admission, decision, record_attempt=True, **options)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve, admissions))
    accepted, rejected = sorted(results, key=lambda value: not value.allowed)
    assert accepted.allowed and accepted.global_used == 1
    assert rejected.reason == "global_rate_limited" and rejected.soft_limited is not hard_wins
    assert rejected.global_used == 1


def test_active_defaults_and_setting_bundle(clock):
    config = ActiveConfig.from_settings({})
    assert config == ActiveConfig(frozenset(), 1.5, 300, 2, 12, 300, 8, 20)
    assert evaluate(ActionGate(config, clock=clock), candidate(clock)).reason == "unauthorized"
    assert ActiveConfig.from_settings({
        "SOCIAL_ACTIVE_GROUP_ALLOWLIST": "200, 201",
        "SOCIAL_ACTIVE_SETTLE_SECONDS": "0",
        "SOCIAL_ACTIVE_COOLDOWN_SECONDS": "10.5",
        "SOCIAL_ACTIVE_MAX_PER_GROUP_HOUR": "3",
        "SOCIAL_ACTIVE_MAX_GLOBAL_HOUR": "24",
        "SOCIAL_ACTIVE_MAX_REPLY_CHARS": "412",
        "SOCIAL_ACTIVE_REPLY_TIMEOUT_SECONDS": "5.25",
        "SOCIAL_ACTIVE_MAX_AGE_SECONDS": "18",
    }) == ActiveConfig(frozenset({200, 201}), 0, 10.5, 3, 24, 412, 5.25, 18)


@pytest.mark.parametrize(("name", "value"), [
    ("GROUP_ALLOWLIST", "200,private-setting-value"),
    ("GROUP_ALLOWLIST", ",".join(map(str, range(1, 258)))),
    ("SETTLE_SECONDS", "-1"),
    ("SETTLE_SECONDS", "10.1"),
    ("SETTLE_SECONDS", "nan"),
    ("COOLDOWN_SECONDS", "-1"),
    ("COOLDOWN_SECONDS", "3600.1"),
    ("MAX_PER_GROUP_HOUR", "0"),
    ("MAX_PER_GROUP_HOUR", "61"),
    ("MAX_GLOBAL_HOUR", "121"),
    ("MAX_REPLY_CHARS", "1.1"),
    ("MAX_REPLY_CHARS", "1001"),
    ("REPLY_TIMEOUT_SECONDS", "inf"),
    ("REPLY_TIMEOUT_SECONDS", "0"),
    ("MAX_AGE_SECONDS", "60.1"),
    ("MAX_AGE_SECONDS", "0"),
])
def test_active_config_errors_do_not_log_setting_values(name, value):
    with pytest.raises(SocialConfigurationError, match=f"SOCIAL_ACTIVE_{name}") as error:
        ActiveConfig.from_settings({f"SOCIAL_ACTIVE_{name}": value})
    assert "private-setting-value" not in str(error.value)


@pytest.mark.parametrize(("reason", "changes"), [
    ("disabled", {"active": False}),
    ("unauthorized", {"authorized": False}),
    ("blocked_by_explicit_task", {"explicit_conflict": True}),
    ("busy", {"social_conflict": True}),
])
def test_authorization_and_conflicts_reject_without_attempt(config, clock, reason, changes):
    gate = ActionGate(config, clock=clock)
    item = candidate(clock)
    assert evaluate(gate, item, record_attempt=True, **changes).reason == reason
    assert evaluate(gate, item).global_used == 0


@pytest.mark.parametrize("item", [
    None, SocialCandidate(GROUP, 1, "open_help", 0, 0), SocialCandidate(GROUP, True, "open_help", 1, 0),
    SocialCandidate(GROUP, 1, "open_help", 1, "0"),
])
def test_invalid_candidates_fail_closed(config, clock, item):
    assert evaluate(ActionGate(config, clock=clock), item).reason == "invalid_candidate"


@pytest.mark.parametrize("decision", [None, SocialDecision(DecisionAction.SILENT, DecisionReason.ANSWERED)])
def test_gate_requires_valid_respond_decision(config, clock, decision):
    assert evaluate(ActionGate(config, clock=clock), candidate(clock), decision).reason == "invalid_decision"


def test_separate_decision_and_active_deadlines(config, clock):
    gate = ActionGate(config, clock=clock)
    item = candidate(clock)
    clock.now = 15
    assert evaluate(gate, item, decided_at=9.9).allowed
    assert evaluate(gate, item, decided_at=10).reason == "expired"
    assert evaluate(gate, item, decided_at=-0.1).reason == "expired"
    assert evaluate(gate, item, decided_at=16).reason == "expired"
    assert evaluate(gate, item).reason == "expired"
    clock.now = 20
    assert evaluate(gate, item, decided_at=9).reason == "expired"


def test_advisory_check_does_not_charge_and_attempt_reserves_once(config, clock):
    gate = ActionGate(config, clock=clock)
    item = candidate(clock)
    assert evaluate(gate, item).allowed
    assert evaluate(gate, item).global_used == 0
    sent = evaluate(gate, item, record_attempt=True)
    assert sent.allowed and sent.global_used == sent.group_used == sent.tracked_groups == 1
    assert sent.cooldown_remaining == 300
    duplicate = evaluate(gate, item, record_attempt=True)
    assert duplicate.reason == "duplicate" and duplicate.global_used == 1
    gate.clear()
    assert evaluate(gate, item).global_used == 0


def test_cooldown_and_group_hour_limit_use_rolling_monotonic_time(config, clock):
    gate = ActionGate(config, clock=clock)
    assert evaluate(gate, candidate(clock), record_attempt=True).allowed
    clock.now = 299.5
    blocked = evaluate(gate, candidate(clock, 2), record_attempt=True)
    assert blocked.reason == "cooldown" and blocked.cooldown_remaining == 0.5
    assert blocked.global_used == 1
    clock.now = 300
    assert evaluate(gate, candidate(clock, 2), record_attempt=True).allowed
    clock.now = 3599.99
    assert evaluate(gate, candidate(clock, 3)).reason == "group_rate_limited"
    clock.now = 3600
    assert evaluate(gate, candidate(clock, 3), record_attempt=True).group_used == 2


def test_zero_ordinary_cooldown_still_charges_the_hourly_budget(clock):
    config = ActiveConfig.from_settings({
        "SOCIAL_ACTIVE_GROUP_ALLOWLIST": str(GROUP.chat_id),
        "SOCIAL_ACTIVE_COOLDOWN_SECONDS": "0",
    })
    gate = ActionGate(config, clock=clock)

    first = evaluate(gate, candidate(clock), record_attempt=True)
    second = evaluate(gate, candidate(clock, 2), record_attempt=True)
    assert first.allowed and second.allowed and second.cooldown_remaining == 0
    assert second.group_used == 2 and second.global_used == 2
    assert evaluate(gate, candidate(clock, 3), record_attempt=True).reason == "group_rate_limited"


@pytest.mark.parametrize("scope", [ANOTHER, GroupKey("qq", "222", 200), GroupKey("other", "100", 200)])
def test_group_history_isolated_and_global_limit_shared(config, clock, scope):
    gate = ActionGate(replace(config, max_global_hour=2), clock=clock)
    assert evaluate(gate, candidate(clock), record_attempt=True).allowed
    clock.now = 1
    isolated = evaluate(gate, candidate(clock, key=scope), record_attempt=True)
    assert isolated.allowed and isolated.group_used == 1 and isolated.global_used == 2
    clock.now = 3599.9
    fresh_bot = GroupKey("qq", "444", 200)
    assert evaluate(gate, candidate(clock, key=fresh_bot)).reason == "global_rate_limited"
    clock.now = 3600
    assert evaluate(gate, candidate(clock, key=fresh_bot), record_attempt=True).allowed


def test_capacity_rejects_new_group_until_records_expire(config, clock):
    gate = ActionGate(replace(config, max_per_group_hour=1), clock=clock, max_tracked_groups=1)
    assert evaluate(gate, candidate(clock), record_attempt=True).allowed
    clock.now = 3599.9
    gate.prune()
    assert evaluate(gate, candidate(clock, key=ANOTHER), record_attempt=True).reason == "capacity_exceeded"
    assert evaluate(gate, candidate(clock, 2)).reason == "group_rate_limited"
    clock.now = 3600
    gate.prune()
    assert evaluate(gate, candidate(clock, key=ANOTHER), record_attempt=True).allowed


@pytest.mark.parametrize("different_groups", [False, True])
def test_atomic_attempt_registration_across_workers(config, clock, different_groups):
    gate = ActionGate(replace(config, max_global_hour=1), clock=clock)
    barrier = Barrier(8, timeout=3)

    def attempt(index):
        scope = GroupKey("qq", str(index + 100), GROUP.chat_id) if different_groups else GROUP
        item = candidate(clock, key=scope)
        barrier.wait()
        return evaluate(gate, item, record_attempt=True)

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(attempt, range(8)))
    assert sum(result.allowed for result in results) == 1
    reason = "global_rate_limited" if different_groups else "duplicate"
    assert all(result.reason == reason for result in results if not result.allowed)
