"""Shared timing policy and advisory social participation limits."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from types import MappingProxyType
from typing import Literal

from .action_gate import CONVERSATION_MAX_AGE, ActiveConfig
from .continuation import ContinuationConfig
from .conversation_decision import ConversationDecisionConfig
from .decision_runtime import _CONVERSATION_TIMEOUT, _CONVERSATION_TTL
from .group_context import GroupKey
from .observation_config import ObservationConfig, ObservationPlan, ObservationTiming
from .perception import SocialConfigurationError, _setting, read_social_allowlist, read_social_flag
from .social_activity import ActivityLevel, ActivityLevelReason, ActivitySnapshot
from .social_budget import HourlyLimit, SendBudget, SoftBudgetPlan
from .social_decision import DecisionConfig
from .social_reply import CONVERSATION_REPLY_TIMEOUT


_PREVIEW_KEY = "SOCIAL_PARTICIPATION_PREVIEW_ENABLED"
_PROFILE_KEY = "SOCIAL_PARTICIPATION_PROFILE"
_TIMING_ENABLED_KEY = "SOCIAL_PARTICIPATION_TIMING_ENABLED"
_BUDGET_ENABLED_KEY = "SOCIAL_PARTICIPATION_BUDGET_ENABLED"
_GROUP_PROFILES_KEY = "SOCIAL_PARTICIPATION_TIMING_GROUP_PROFILES"
_ACTIVITY_KEY = "SOCIAL_ACTIVITY_ENABLED"
_MAX_BATCH_WAIT = 5.0
_MAX_CONTINUATION_AGE = 60.0
_MAX_CONTINUATION_TURNS = 3
_MAX_CONTINUATION_EVALUATIONS = 3


class ParticipationProfile(StrEnum):
    CONSERVATIVE = "conservative"
    BALANCED = "balanced"
    SOCIAL = "social"


@dataclass(frozen=True, slots=True)
class ParticipationConfig:
    preview_enabled: bool = False
    profile: ParticipationProfile = ParticipationProfile.CONSERVATIVE

    def __post_init__(self) -> None:
        if type(self.preview_enabled) is not bool:
            raise SocialConfigurationError(f"{_PREVIEW_KEY} 必须是布尔值")
        if not isinstance(self.profile, ParticipationProfile):
            raise SocialConfigurationError(f"{_PROFILE_KEY} 必须是 conservative、balanced 或 social")

    @classmethod
    def from_settings(cls, settings: Mapping[str, str | None]) -> "ParticipationConfig":
        raw = _setting(settings, _PROFILE_KEY, ParticipationProfile.CONSERVATIVE)
        try:
            profile = ParticipationProfile(raw.lower())
        except ValueError:
            raise SocialConfigurationError(f"{_PROFILE_KEY} 必须是 conservative、balanced 或 social") from None
        return cls(preview_enabled=read_social_flag(settings, _PREVIEW_KEY), profile=profile)


@dataclass(frozen=True, slots=True)
class ParticipationTargets:
    ordinary_cooldown_seconds: float
    sends_per_group_hour: int
    classifications_per_group_hour: int
    continuation_cooldown_seconds: float
    continuation_window_seconds: float


_TARGETS = {
    ParticipationProfile.CONSERVATIVE: ParticipationTargets(300.0, 2, 10, 3.0, 15.0),
    ParticipationProfile.BALANCED: ParticipationTargets(90.0, 6, 20, 2.0, 20.0),
    ParticipationProfile.SOCIAL: ParticipationTargets(30.0, 12, 30, 2.0, 20.0),
}

_TIMING_TARGETS = {
    ActivityLevel.LOW: (2, 1.2, 10.0),
    ActivityLevel.MEDIUM: (3, 1.5, 15.0),
    ActivityLevel.HIGH: (6, 2.0, 20.0),
}


@dataclass(frozen=True, slots=True)
class ParticipationLimits:
    candidates: HourlyLimit
    classifications: HourlyLimit
    sends: HourlyLimit
    ordinary_cooldown_seconds: float
    continuation_cooldown_seconds: float
    continuation_window_seconds: float
    continuation_max_age_seconds: float
    continuation_max_turns: int
    continuation_max_evaluations: int
    continuation_max_groups: int
    max_inflight: int
    classification_timeout_seconds: float
    generation_timeout_seconds: float
    active_max_age_seconds: float
    candidate_ttl_seconds: float
    active_candidate_ttl_seconds: float


@dataclass(frozen=True, slots=True)
class PolicyPreview:
    profile: ParticipationProfile
    preview_enabled: bool
    activity_level: ActivityLevel | None
    activity_reason: ActivityLevelReason | Literal["preview_disabled", "no_activity", "sample_capacity"]
    timing: ObservationTiming
    hard_limits: ParticipationLimits
    limits: ParticipationLimits
    targets: ParticipationTargets | None = None
    runtime_effective: Literal[False] = field(default=False, init=False)


def _adaptive_timing(
    timing: ObservationTiming, activity: ActivitySnapshot | None,
) -> tuple[ObservationTiming, ActivityLevelReason | Literal["no_activity", "sample_capacity"], bool]:
    if activity is None:
        reason = "no_activity"
    elif activity.message_window_truncated:
        reason = "sample_capacity"
    else:
        reason = activity.fallback_reason or activity.level_reason

    deadline = min(timing.max_wait_seconds, _MAX_BATCH_WAIT)
    usable = activity is not None and not activity.message_window_truncated and activity.fallback_reason is None
    if usable:
        minimum, quiet, cooldown = _TIMING_TARGETS[activity.level]
        timing = replace(
            timing,
            min_messages=min(timing.max_messages, max(timing.min_messages, minimum)),
            quiet_seconds=min(timing.quiet_seconds, quiet),
            cooldown_seconds=max(timing.cooldown_seconds, cooldown),
        )
    return replace(timing, max_wait_seconds=deadline, quiet_seconds=min(timing.quiet_seconds, deadline)), reason, usable


def _group_profiles(
    settings: Mapping[str, str | None], allowed_groups: frozenset[int],
) -> dict[int, ParticipationProfile]:
    raw = _setting(settings, _GROUP_PROFILES_KEY)
    parts = raw.split(",", 256) if raw else []
    error = f"{_GROUP_PROFILES_KEY} 必须是至多 256 个互不重复的 群号:档位 项"
    if len(parts) > 256:
        raise SocialConfigurationError(error)
    profiles: dict[int, ParticipationProfile] = {}
    for part in parts:
        group, separator, name = part.partition(":")
        try:
            ids = read_social_allowlist({_GROUP_PROFILES_KEY: group}, _GROUP_PROFILES_KEY)
            profile = ParticipationProfile(name.strip().lower())
        except ValueError:
            raise SocialConfigurationError(error) from None
        if not separator or len(ids) != 1 or (group_id := next(iter(ids))) in profiles:
            raise SocialConfigurationError(error)
        profiles[group_id] = profile
    return {group: profile for group, profile in profiles.items() if group in allowed_groups}


@dataclass(frozen=True, slots=True)
class RuntimeParticipationConfig:
    """One validated startup view of the existing runtime settings."""

    activity: bool | None
    timing: bool | None
    budget: bool | None
    profiles: Mapping[int, ParticipationProfile] | None = field(repr=False)

    @classmethod
    def from_settings(cls, settings: Mapping[str, str | None], locally_allowed: frozenset[int]) -> "RuntimeParticipationConfig":
        def flag(name: str) -> bool | None:
            try:
                return read_social_flag(settings, name)
            except SocialConfigurationError:
                return None

        activity, timing, budget = map(flag, (_ACTIVITY_KEY, _TIMING_ENABLED_KEY, _BUDGET_ENABLED_KEY))
        profiles = None
        try:
            profiles = MappingProxyType(_group_profiles(settings, locally_allowed)) if timing or budget else MappingProxyType({})
        except SocialConfigurationError:
            pass
        return cls(activity, timing, budget, profiles)

    def for_path(self, enabled: bool | None, allowed: frozenset[int]) -> tuple[str, dict[int, ParticipationProfile]]:
        if enabled is None or (enabled and self.profiles is None):
            return "configuration_error", {}
        if not enabled:
            return "disabled", {}
        profiles = {key: profile for key, profile in (self.profiles or {}).items() if key in allowed}
        return ("configured" if profiles else "no_configured_authorized_groups"), profiles


def _profile_classifications(limit: HourlyLimit, target: ParticipationTargets) -> HourlyLimit:
    return replace(limit, per_group=min(limit.per_group, target.classifications_per_group_hour))


def _profile_sends(budget: SendBudget, target: ParticipationTargets) -> SendBudget:
    return SendBudget(
        replace(budget.attempts, per_group=min(budget.attempts.per_group, target.sends_per_group_hour)),
        max(budget.ordinary_cooldown_seconds, target.ordinary_cooldown_seconds),
        max(budget.continuation_cooldown_seconds, target.continuation_cooldown_seconds),
    )


class RuntimeBudgetPolicy:
    """Resolve optional soft limits without storing consumption."""

    def __init__(
        self, profiles: Mapping[int, ParticipationProfile], classifications: HourlyLimit, sends: SendBudget | None,
        activity_snapshot: Callable[[GroupKey], ActivitySnapshot | None],
    ) -> None:
        self.profiles = MappingProxyType(dict(profiles))
        self._classifications = classifications
        self._sends = sends
        self._activity_snapshot = activity_snapshot

    @classmethod
    def from_settings(
        cls, settings: Mapping[str, str | None], *, allowed_groups: frozenset[int],
        conversation: ConversationDecisionConfig, active: ActiveConfig | None,
        continuation: ContinuationConfig | None, activity_snapshot: Callable[[GroupKey], ActivitySnapshot | None],
    ) -> "RuntimeBudgetPolicy | None":
        if not read_social_flag(settings, _BUDGET_ENABLED_KEY):
            return None
        return cls.for_profiles(
            _group_profiles(settings, allowed_groups), conversation, active, continuation, activity_snapshot,
        )

    @classmethod
    def for_profiles(
        cls, profiles: Mapping[int, ParticipationProfile], conversation: ConversationDecisionConfig,
        active: ActiveConfig | None, continuation: ContinuationConfig | None,
        activity_snapshot: Callable[[GroupKey], ActivitySnapshot | None],
    ) -> "RuntimeBudgetPolicy":
        return cls(
            profiles,
            HourlyLimit(conversation.max_per_group_hour, conversation.max_global_hour),
            SendBudget(
                HourlyLimit(active.max_per_group_hour, active.max_global_hour), active.cooldown_seconds,
                continuation.cooldown_seconds if continuation is not None else active.cooldown_seconds,
            ) if active is not None else None,
            activity_snapshot,
        )

    def __call__(self, key: GroupKey) -> SoftBudgetPlan | None:
        profile = self.profiles.get(key.chat_id)
        if profile is None:
            return None
        try:
            activity = self._activity_snapshot(key)
            level = activity.level.value if activity is not None else None
            if activity is None:
                reason = "no_activity"
            elif activity.message_window_truncated:
                reason = "sample_capacity"
            elif activity.fallback_reason is not None:
                reason = activity.fallback_reason
            else:
                target = _TARGETS[profile]
                return SoftBudgetPlan(
                    profile, level, activity.level_reason, _profile_classifications(self._classifications, target),
                    _profile_sends(self._sends, target) if self._sends is not None else None, True,
                )
        except Exception:
            level, reason = None, "policy_error"
        return SoftBudgetPlan(profile, level, reason, self._classifications, self._sends, False)


class RuntimeTimingPolicy:
    """Resolve the observation portion of the preview for explicitly configured groups."""

    def __init__(
        self, profiles: Mapping[int, ParticipationProfile], observation: ObservationConfig,
        activity_snapshot: Callable[[GroupKey], ActivitySnapshot | None],
    ) -> None:
        self.profiles = MappingProxyType(dict(profiles))
        self._fixed = ObservationTiming.from_config(observation)
        self._activity_snapshot = activity_snapshot

    @classmethod
    def from_settings(
        cls, settings: Mapping[str, str | None], *, allowed_groups: frozenset[int],
        observation: ObservationConfig, activity_snapshot: Callable[[GroupKey], ActivitySnapshot | None],
    ) -> "RuntimeTimingPolicy | None":
        if not read_social_flag(settings, _TIMING_ENABLED_KEY):
            return None
        return cls(_group_profiles(settings, allowed_groups), observation, activity_snapshot)

    def __call__(self, key: GroupKey) -> ObservationPlan | None:
        profile = self.profiles.get(key.chat_id)
        if profile is None:
            return None
        try:
            activity = self._activity_snapshot(key)
            timing, reason, usable = _adaptive_timing(self._fixed, activity)
        except Exception:
            return ObservationPlan(self._fixed, profile, None, "policy_error")
        return ObservationPlan(
            timing if usable else self._fixed, profile, activity.level if activity is not None else None, reason, usable,
        )


def preview_policy(
    activity: ActivitySnapshot | None = None, *,
    experiment: ParticipationConfig = ParticipationConfig(),
    observation: ObservationConfig = ObservationConfig(),
    decision: DecisionConfig = DecisionConfig(),
    conversation: ConversationDecisionConfig = ConversationDecisionConfig(),
    active: ActiveConfig = ActiveConfig(),
    continuation: ContinuationConfig = ContinuationConfig(),
) -> PolicyPreview:
    """Compute advisory settings. The caller still owns all authorization and accounting."""
    timing = ObservationTiming.from_config(observation)
    candidate_ttl = min(decision.candidate_ttl, _CONVERSATION_TTL)
    active_max_age = min(active.max_age_seconds, CONVERSATION_MAX_AGE)
    hard = ParticipationLimits(
        candidates=HourlyLimit(observation.max_per_group_hour, observation.max_global_hour),
        classifications=HourlyLimit(conversation.max_per_group_hour, conversation.max_global_hour),
        sends=HourlyLimit(active.max_per_group_hour, active.max_global_hour),
        ordinary_cooldown_seconds=active.cooldown_seconds,
        continuation_cooldown_seconds=continuation.cooldown_seconds,
        continuation_window_seconds=continuation.window_seconds,
        continuation_max_age_seconds=continuation.max_age_seconds,
        continuation_max_turns=continuation.max_turns,
        continuation_max_evaluations=continuation.max_evaluations,
        continuation_max_groups=continuation.max_groups,
        max_inflight=decision.max_inflight,
        classification_timeout_seconds=min(decision.timeout_seconds, _CONVERSATION_TIMEOUT),
        generation_timeout_seconds=min(active.reply_timeout_seconds, CONVERSATION_REPLY_TIMEOUT),
        active_max_age_seconds=active_max_age,
        candidate_ttl_seconds=candidate_ttl,
        active_candidate_ttl_seconds=min(candidate_ttl, active_max_age),
    )
    level = activity.level if activity is not None else None
    if not experiment.preview_enabled:
        return PolicyPreview(experiment.profile, False, level, "preview_disabled", timing, hard, hard)

    target = _TARGETS[experiment.profile]
    continuation_age = min(continuation.max_age_seconds, _MAX_CONTINUATION_AGE)
    sends = _profile_sends(
        SendBudget(hard.sends, hard.ordinary_cooldown_seconds, hard.continuation_cooldown_seconds), target,
    )
    limits = replace(
        hard,
        classifications=_profile_classifications(hard.classifications, target),
        sends=sends.attempts,
        ordinary_cooldown_seconds=sends.ordinary_cooldown_seconds,
        continuation_cooldown_seconds=sends.continuation_cooldown_seconds,
        continuation_window_seconds=min(continuation.window_seconds, target.continuation_window_seconds, continuation_age),
        continuation_max_age_seconds=continuation_age,
        continuation_max_turns=min(continuation.max_turns, _MAX_CONTINUATION_TURNS),
        continuation_max_evaluations=min(continuation.max_evaluations, _MAX_CONTINUATION_EVALUATIONS),
    )
    timing, reason, _ = _adaptive_timing(timing, activity)
    return PolicyPreview(experiment.profile, True, level, reason, timing, hard, limits, target)
