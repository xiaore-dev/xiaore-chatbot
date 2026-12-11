from collections.abc import Callable
from dataclasses import asdict, replace
from itertools import product

import pytest

from chatbot.action_gate import ActiveConfig
from chatbot.continuation import ContinuationConfig
from chatbot.conversation_decision import ConversationDecisionConfig
from chatbot.group_context import GroupKey
from chatbot.observation_config import ObservationConfig
from chatbot.perception import SocialConfigurationError
from chatbot.social_activity import ActivityLevel, ActivityMeter, ActivitySnapshot
from chatbot.social_decision import DecisionConfig
from chatbot.social_policy import (
    ParticipationConfig, ParticipationProfile, RuntimeBudgetPolicy, RuntimeParticipationConfig, RuntimeTimingPolicy,
    preview_policy,
)


TIMING_ENABLED = "SOCIAL_PARTICIPATION_TIMING_ENABLED"
GROUP_PROFILES = "SOCIAL_PARTICIPATION_TIMING_GROUP_PROFILES"
BUDGET_ENABLED = "SOCIAL_PARTICIPATION_BUDGET_ENABLED"


@pytest.mark.parametrize(("activity", "timing", "budget"), tuple(product((False, True), repeat=3)))
def test_shared_runtime_switches_keep_independent_path_scopes(activity, timing, budget):
    config = RuntimeParticipationConfig.from_settings({
        "SOCIAL_ACTIVITY_ENABLED": str(activity), TIMING_ENABLED: str(timing), BUDGET_ENABLED: str(budget),
        GROUP_PROFILES: "200:balanced,201:social,202:conservative",
    }, frozenset({200, 201}))
    assert config.activity is activity
    assert config.for_path(config.timing, frozenset({200, 202})) == (
        ("configured", {200: ParticipationProfile.BALANCED}) if timing else ("disabled", {})
    )
    assert config.for_path(config.budget, frozenset({201, 202})) == (
        ("configured", {201: ParticipationProfile.SOCIAL}) if budget else ("disabled", {})
    )


def test_invalid_shared_profile_and_invalid_single_switch_are_separate():
    base = {"SOCIAL_ACTIVITY_ENABLED": "true", TIMING_ENABLED: "bad", BUDGET_ENABLED: "true"}
    config = RuntimeParticipationConfig.from_settings(base | {GROUP_PROFILES: "200:social"}, frozenset({200}))
    assert config.activity and config.timing is None
    assert config.for_path(config.budget, frozenset({200}))[0] == "configured"
    invalid = RuntimeParticipationConfig.from_settings(base | {GROUP_PROFILES: "200:bad"}, frozenset({200}))
    assert invalid.activity and invalid.for_path(invalid.budget, frozenset({200})) == ("configuration_error", {})


def test_default_hard_budgets_flatten_all_profiles():
    activity = _activity(12)
    policy = RuntimeBudgetPolicy.from_settings(
        {BUDGET_ENABLED: "true", GROUP_PROFILES: "200:conservative,201:balanced,202:social"},
        allowed_groups=frozenset({200, 201, 202}), conversation=ConversationDecisionConfig(),
        active=ActiveConfig(), continuation=ContinuationConfig(), activity_snapshot=lambda _: activity,
    )
    plans = [policy(GroupKey("qq", "100", group)) for group in (200, 201, 202)]
    assert len({plan.profile for plan in plans}) == 3
    assert len({(plan.classifications, plan.sends) for plan in plans}) == 1


def _activity(count: int) -> ActivitySnapshot:
    now = 0.0
    meter = ActivityMeter(clock=lambda: now)
    key = GroupKey("synthetic", "100", 200)
    for index in range(count):
        now = index * 10.0 / max(1, count - 1)
        assert meter.record_message(key, message_id=index + 1, sender_id=300, authorized=True)
    return meter.snapshot(key)


@pytest.mark.parametrize("count", [3, 12, 45])
def test_runtime_budgets_match_preview_targets_for_warm_activity(count):
    activity = _activity(count)
    conversation = ConversationDecisionConfig(max_per_group_hour=40, max_global_hour=55)
    active = ActiveConfig(cooldown_seconds=10, max_per_group_hour=20, max_global_hour=25)
    continuation = ContinuationConfig(cooldown_seconds=1)
    settings = {BUDGET_ENABLED: "true", GROUP_PROFILES: "200:conservative,201:balanced,202:social,203:social"}
    options = dict(
        allowed_groups=frozenset({200, 201, 202}), conversation=conversation, active=active,
        continuation=continuation, activity_snapshot=lambda _key: activity,
    )
    assert RuntimeBudgetPolicy.from_settings({GROUP_PROFILES: "invalid"}, **options) is None
    policy = RuntimeBudgetPolicy.from_settings(settings, **options)
    for group, profile in zip((200, 201, 202), ParticipationProfile, strict=True):
        value = policy(GroupKey("qq", "123", group))
        expected = preview_policy(
            activity, conversation=conversation, active=active, continuation=continuation,
            experiment=ParticipationConfig(True, profile),
        )
        assert value.adaptive and value.activity_level == activity.level
        assert value.classifications == expected.limits.classifications
        assert value.sends.attempts == expected.limits.sends
        assert value.sends.ordinary_cooldown_seconds == expected.limits.ordinary_cooldown_seconds
        assert value.sends.continuation_cooldown_seconds == expected.limits.continuation_cooldown_seconds
    assert policy(GroupKey("qq", "123", 203)) is None


@pytest.mark.parametrize(("activity", "reason"), [
    (None, "no_activity"), (ActivitySnapshot(), "cold_start"),
    (replace(ActivitySnapshot(), message_window_truncated=True), "sample_capacity"),
])
def test_runtime_budget_uses_fixed_limits_when_activity_is_unavailable(activity, reason):
    policy = RuntimeBudgetPolicy.from_settings(
        {BUDGET_ENABLED: "true", GROUP_PROFILES: "200:conservative"}, allowed_groups=frozenset({200}),
        conversation=ConversationDecisionConfig(max_per_group_hour=40), active=None, continuation=None,
        activity_snapshot=lambda _key: activity,
    )
    result = policy(GroupKey("qq", "123", 200))
    assert not result.adaptive and result.reason == reason
    assert result.classifications.per_group == 40 and result.sends is None


def test_budget_configuration_failure_and_snapshot_exception_are_safe():
    def fail(_key):
        raise RuntimeError("private activity failure")

    options = dict(
        allowed_groups=frozenset({200}), conversation=ConversationDecisionConfig(max_per_group_hour=7),
        active=ActiveConfig(max_per_group_hour=1), continuation=None, activity_snapshot=fail,
    )
    with pytest.raises(SocialConfigurationError, match=GROUP_PROFILES):
        RuntimeBudgetPolicy.from_settings({BUDGET_ENABLED: "true", GROUP_PROFILES: "200:invalid"}, **options)
    policy = RuntimeBudgetPolicy.from_settings({BUDGET_ENABLED: "true", GROUP_PROFILES: "200:social"}, **options)
    result = policy(GroupKey("qq", "123", 200))
    assert not result.adaptive and result.reason == "policy_error"
    assert result.classifications.per_group == 7 and result.sends.attempts.per_group == 1


@pytest.mark.parametrize(("count", "level"), [(3, "low"), (12, "medium"), (45, "high")])
def test_runtime_timing_matches_preview_for_each_group_profile(count, level):
    config = ObservationConfig(min_messages=1, quiet_seconds=3, max_wait_seconds=8, cooldown_seconds=5)
    fixed_profile = {TIMING_ENABLED: "false", GROUP_PROFILES: "invalid"}
    settings = {TIMING_ENABLED: "true", GROUP_PROFILES: "200:conservative,201:balanced,202:social,203:social"}
    activity = _activity(count)
    args = dict(allowed_groups=frozenset({200, 201, 202, 204}), observation=config, activity_snapshot=lambda _: activity)
    assert RuntimeTimingPolicy.from_settings(fixed_profile, **args) is None
    policy = RuntimeTimingPolicy.from_settings(settings, **args)

    for group_id, profile in zip((200, 201, 202), ParticipationProfile, strict=True):
        plan = policy(GroupKey("qq", "100", group_id))
        expected = preview_policy(activity, observation=config, experiment=ParticipationConfig(True, profile))
        assert plan.profile is profile and plan.activity_level == level
        assert plan.adaptive and plan.timing == expected.timing
    assert policy(GroupKey("qq", "100", 203)) is None  # Configured but not authorized.
    assert policy(GroupKey("qq", "100", 204)) is None  # Authorized but not configured.


@pytest.mark.parametrize("raw", ["200:social,0200:balanced", "200:unknown", "0:balanced", "200:social,", "200"])
def test_invalid_runtime_group_profiles_fail_atomically_without_echoing_ids(raw):
    with pytest.raises(SocialConfigurationError) as failure:
        RuntimeTimingPolicy.from_settings(
            {TIMING_ENABLED: "true", GROUP_PROFILES: raw}, allowed_groups=frozenset({200}),
            observation=ObservationConfig(), activity_snapshot=lambda _key: None,
        )
    assert "200" not in str(failure.value)


@pytest.mark.parametrize(
    ("activity", "reason"), [
        (lambda: None, "no_activity"),
        (lambda: _activity(1), "cold_start"),
        (lambda: replace(_activity(45), message_window_truncated=True), "sample_capacity"),
    ],
)
def test_runtime_uses_full_fixed_timing_when_activity_is_unavailable(activity, reason):
    config = ObservationConfig(quiet_seconds=7, max_wait_seconds=8)
    policy = RuntimeTimingPolicy({200: ParticipationProfile.SOCIAL}, config, lambda _key: activity())
    result = policy(GroupKey("qq", "100", 200))
    assert result.profile is ParticipationProfile.SOCIAL and not result.adaptive and result.reason == reason
    assert result.timing == preview_policy(observation=config).timing


def test_runtime_activity_failure_has_fixed_timing_and_can_recover():
    def snapshot(_key):
        return next(activity)()

    def fail():
        raise RuntimeError("private activity exception")

    activity = iter((fail, lambda: _activity(45)))
    policy = RuntimeTimingPolicy({200: ParticipationProfile.BALANCED}, ObservationConfig(), snapshot)
    key = GroupKey("qq", "100", 200)
    failed = policy(key)
    assert failed.reason == "policy_error" and failed.profile is ParticipationProfile.BALANCED
    assert not failed.adaptive and failed.timing == preview_policy().timing
    assert policy(key).adaptive


def test_preview_defaults_preserve_fixed_configuration():
    observation = ObservationConfig(quiet_seconds=7, max_wait_seconds=8, min_messages=4, cooldown_seconds=13)
    continuation = ContinuationConfig(max_age_seconds=70, max_turns=4, max_evaluations=5)
    experiment = ParticipationConfig.from_settings({})
    result = preview_policy(_activity(45), observation=observation, continuation=continuation, experiment=experiment)

    assert not result.runtime_effective
    assert not result.preview_enabled
    assert result.activity_reason == "preview_disabled"
    assert result.profile is ParticipationProfile.CONSERVATIVE
    assert result.targets is None
    assert result.limits == result.hard_limits
    assert result.limits.continuation_max_age_seconds == 70
    assert result.limits.continuation_max_turns == 4
    assert result.limits.continuation_max_evaluations == 5
    assert result.timing.quiet_seconds == 7
    assert result.timing.max_wait_seconds == 8
    assert result.timing.min_messages == 4
    assert result.timing.cooldown_seconds == 13


@pytest.mark.parametrize("count,level,minimum,quiet,cooldown", [
    (3, ActivityLevel.LOW, 2, 1.2, 10.0),
    (12, ActivityLevel.MEDIUM, 3, 1.5, 15.0),
    (45, ActivityLevel.HIGH, 6, 2.0, 20.0),
])
def test_preview_uses_activity_table_within_admin_limits(count, level, minimum, quiet, cooldown):
    config = ObservationConfig(
        min_messages=1, quiet_seconds=2, cooldown_seconds=5, max_wait_seconds=8,
        max_messages=8, max_pending_groups=4, max_tracked_groups=6, state_ttl=90,
    )
    result = preview_policy(_activity(count), experiment=ParticipationConfig(True), observation=config)
    timing = result.timing
    assert result.activity_level is level
    assert (timing.min_messages, timing.quiet_seconds, timing.cooldown_seconds) == (minimum, quiet, cooldown)
    assert timing.max_wait_seconds == 5
    assert (timing.max_messages, timing.max_pending_groups, timing.max_tracked_groups, timing.state_ttl) == (8, 4, 6, 90)
    assert not result.runtime_effective


@pytest.mark.parametrize("count", [0, 1, 2])
def test_preview_falls_back_to_fixed_cadence_for_insufficient_sample(count):
    cold = _activity(count)
    result = preview_policy(
        cold, experiment=ParticipationConfig(True),
        observation=ObservationConfig(quiet_seconds=2.5, cooldown_seconds=25, min_messages=4),
    )
    assert cold.fallback_reason is not None
    assert result.activity_reason == cold.fallback_reason
    assert (result.timing.min_messages, result.timing.quiet_seconds, result.timing.cooldown_seconds) == (4, 2.5, 25)


def test_preview_falls_back_when_activity_sample_is_truncated():
    activity = replace(_activity(45), message_window_truncated=True)
    result = preview_policy(activity, experiment=ParticipationConfig(True))
    assert result.activity_level is ActivityLevel.HIGH
    assert result.activity_reason == "sample_capacity"
    assert result.timing.min_messages == ObservationConfig().min_messages
    assert result.timing.cooldown_seconds == ObservationConfig().cooldown_seconds


@pytest.mark.parametrize("profile,seconds,sends,classifications,cooldown,window", [
    ("conservative", 300.0, 2, 10, 3.0, 15.0),
    ("balanced", 90.0, 6, 20, 2.0, 20.0),
    ("social", 30.0, 12, 30, 2.0, 20.0),
])
def test_profile_targets_compose_with_explicit_admin_headroom(profile, seconds, sends, classifications, cooldown, window):
    config = ParticipationConfig.from_settings({
        "SOCIAL_PARTICIPATION_PREVIEW_ENABLED": "true",
        "SOCIAL_PARTICIPATION_PROFILE": f" {profile.title()} ",
    })
    result = preview_policy(
        experiment=config,
        conversation=ConversationDecisionConfig(max_per_group_hour=40, max_global_hour=55),
        active=ActiveConfig(cooldown_seconds=10, max_per_group_hour=20, max_global_hour=25),
        continuation=ContinuationConfig(
            cooldown_seconds=1, window_seconds=25, max_age_seconds=75, max_turns=4, max_evaluations=5,
        ),
    )
    assert result.profile.value == profile
    assert result.activity_reason == "no_activity"
    assert result.targets is not None
    limits = result.limits
    assert limits.ordinary_cooldown_seconds == seconds
    assert (limits.sends.per_group, limits.sends.global_limit) == (sends, 25)
    assert (limits.classifications.per_group, limits.classifications.global_limit) == (classifications, 55)
    assert (limits.continuation_cooldown_seconds, limits.continuation_window_seconds) == (cooldown, window)
    assert (limits.continuation_max_age_seconds, limits.continuation_max_turns, limits.continuation_max_evaluations) == (
        60, 3, 3,
    )


def test_hard_limits_dominate_fast_profile():
    config = ParticipationConfig(True, ParticipationProfile.SOCIAL)
    result = preview_policy(
        _activity(44), experiment=config,
        observation=ObservationConfig(
            min_messages=3, max_messages=4, quiet_seconds=0.8, max_wait_seconds=1,
            cooldown_seconds=25, max_per_group_hour=2, max_global_hour=3,
        ),
        conversation=ConversationDecisionConfig(max_per_group_hour=2, max_global_hour=4),
        decision=DecisionConfig(timeout_seconds=1, max_inflight=2, candidate_ttl=3),
        active=ActiveConfig(
            cooldown_seconds=400, max_per_group_hour=1, max_global_hour=3, reply_timeout_seconds=2, max_age_seconds=4,
        ),
        continuation=ContinuationConfig(
            cooldown_seconds=4, window_seconds=5, max_age_seconds=8, max_turns=1, max_evaluations=2, max_groups=3,
        ),
    )
    assert result.limits == result.hard_limits
    assert result.timing.min_messages == result.timing.max_messages == 4
    assert (result.timing.quiet_seconds, result.timing.max_wait_seconds, result.timing.cooldown_seconds) == (0.8, 1, 25)
    assert (result.limits.candidates.per_group, result.limits.candidates.global_limit) == (2, 3)
    assert result.limits.max_inflight == 2
    assert result.limits.classification_timeout_seconds == 1
    assert result.limits.generation_timeout_seconds == 2
    assert result.limits.candidate_ttl_seconds == 3
    assert result.limits.active_max_age_seconds == 4
    assert result.limits.continuation_max_groups == 3


def test_ordinary_stage_deadlines_keep_runtime_specific_caps():
    result = preview_policy(
        experiment=ParticipationConfig(True),
        decision=DecisionConfig(timeout_seconds=60, candidate_ttl=60),
        active=ActiveConfig(reply_timeout_seconds=60, max_age_seconds=60),
    )
    limits = result.hard_limits
    assert (limits.classification_timeout_seconds, limits.generation_timeout_seconds) == (8, 8)
    assert (limits.candidate_ttl_seconds, limits.active_max_age_seconds) == (10, 20)
    assert limits.active_candidate_ttl_seconds == 10


def test_active_candidate_age_is_independent_of_shadow_age():
    result = preview_policy(active=ActiveConfig(max_age_seconds=4))
    assert result.hard_limits.candidate_ttl_seconds == 10
    assert result.hard_limits.active_candidate_ttl_seconds == 4


def test_preview_uses_existing_counts_across_profile_changes():
    same_ledger_snapshot = (2, 2)
    for profile in ParticipationProfile:
        result = preview_policy(experiment=ParticipationConfig(True, profile))
        assert result.hard_limits.sends.rejection(*same_ledger_snapshot) == "group_rate_limited"
        assert result.limits.sends.rejection(*same_ledger_snapshot) == "group_rate_limited"
        assert result.limits.sends.rejection(1, 12) == "global_rate_limited"
        assert result.limits.sends.rejection(0, 0) is None


def test_preview_result_contains_no_authorization_or_scope_data():
    groups = frozenset({792591311})
    experiment = ParticipationConfig(True, ParticipationProfile.SOCIAL)
    authorized_inputs = preview_policy(
        experiment=experiment,
        observation=ObservationConfig(enabled=True, group_allowlist=groups),
        conversation=ConversationDecisionConfig(enabled=True, transfer_group_allowlist=groups),
        decision=DecisionConfig(mode="active", transfer_group_allowlist=groups),
        active=ActiveConfig(group_allowlist=groups),
        continuation=ContinuationConfig(
            enabled=True, group_allowlist=groups, decision_transfer_group_allowlist=groups,
            reply_transfer_group_allowlist=groups, active_group_allowlist=groups,
        ),
    )
    assert authorized_inputs == preview_policy(experiment=experiment)
    assert "792591311" not in str(asdict(authorized_inputs))
    assert authorized_inputs.runtime_effective is False


@pytest.mark.parametrize("setting,value", [
    ("SOCIAL_PARTICIPATION_PREVIEW_ENABLED", "invalid-flag"),
    ("SOCIAL_PARTICIPATION_PROFILE", "invalid-profile"),
    ("SOCIAL_PARTICIPATION_PROFILE", ""),
    ("SOCIAL_PARTICIPATION_PROFILE", "nan"),
])
def test_invalid_experiment_config_does_not_echo_values(setting, value):
    with pytest.raises(SocialConfigurationError, match=setting) as exc:
        ParticipationConfig.from_settings({setting: value})
    if value:
        assert value not in str(exc.value)


@pytest.mark.parametrize("factory,field,value", [
    (ObservationConfig, "quiet_seconds", float("nan")),
    (ObservationConfig, "quiet_seconds", 6),
    (ObservationConfig, "min_messages", 13),
    (DecisionConfig, "timeout_seconds", float("inf")),
    (ActiveConfig, "cooldown_seconds", float("-inf")),
    (ContinuationConfig, "window_seconds", float("inf")),
    (ContinuationConfig, "max_age_seconds", 10),
    (ContinuationConfig, "max_evaluations", 1),
])
def test_invalid_hard_configuration_cannot_enter_preview(factory: Callable, field: str, value):
    with pytest.raises(SocialConfigurationError):
        factory(**{field: value})
