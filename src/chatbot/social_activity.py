"""Bounded local activity measurements for telemetry and offline previews."""

from collections import Counter, OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from math import floor
from time import monotonic
from typing import Literal

from .group_context import GroupKey, _valid_key


_RECENT_WINDOW = 60.0
_ACTIVITY_WINDOW = 300.0
_MIN_SAMPLES = 3
_MIN_SAMPLE_SPAN = 5.0
_MAX_MESSAGES = 4096
_MAX_SPEAKERS_REPORTED = 64
_MAX_FEEDBACK_PER_BUCKET = 2**31 - 1


class ActivityLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ActivityFeedback(StrEnum):
    CANDIDATE = "candidate"
    CLASSIFICATION = "classification"
    GENERATION = "generation"
    RESPOND = "respond"
    SILENT = "silent"
    SPEECH_COOLDOWN = "speech_cooldown"
    SEND_BUDGET = "send_budget"
    SEND_ATTEMPT = "send_attempt"
    SEND_CONFIRMED = "send_confirmed"
    SNAPSHOT_INVALIDATED = "snapshot_invalidated"
    CONTINUATION_EVALUATION = "continuation_evaluation"
    CONTINUATION_CONFIRMED = "continuation_confirmed"


type ActivityFallback = Literal["cold_start", "no_recent_messages"]
type ActivityLevelReason = ActivityFallback | Literal[
    "below_medium_threshold", "medium_threshold", "high_threshold", "hysteresis",
]


@dataclass(frozen=True, slots=True)
class ActivityFeedbackCounts:
    candidate: int = 0
    classification: int = 0
    generation: int = 0
    respond: int = 0
    silent: int = 0
    speech_cooldown: int = 0
    send_budget: int = 0
    send_attempt: int = 0
    send_confirmed: int = 0
    snapshot_invalidated: int = 0
    continuation_evaluation: int = 0
    continuation_confirmed: int = 0


@dataclass(frozen=True, slots=True)
class ActivitySnapshot:
    level: ActivityLevel = ActivityLevel.LOW
    level_reason: ActivityLevelReason = "cold_start"
    fallback_reason: ActivityFallback | None = "cold_start"
    messages_60s: int = 0
    messages_300s: int = 0
    distinct_speakers_300s: int = 0
    last_message_interval_seconds: float | None = None
    message_window_truncated: bool = False
    feedback_300s: ActivityFeedbackCounts = ActivityFeedbackCounts()
    last_send_attempt_at: float | None = None
    last_send_confirmed_at: float | None = None

    @property
    def model_calls_300s(self) -> int:
        return self.feedback_300s.classification + self.feedback_300s.generation

    @property
    def confirmed_bot_share_300s(self) -> float | None:
        confirmed = self.feedback_300s.send_confirmed
        total = self.messages_300s + confirmed
        return confirmed / total if total else None


@dataclass(slots=True, repr=False)
class _GroupActivity:
    touched_at: float
    messages: OrderedDict[int, tuple[float, int]] = field(default_factory=OrderedDict)
    speakers: Counter[int] = field(default_factory=Counter)
    recent: deque[float] = field(default_factory=deque)
    feedback_buckets: OrderedDict[int, Counter[ActivityFeedback]] = field(default_factory=OrderedDict)
    feedback_total: Counter[ActivityFeedback] = field(default_factory=Counter)
    level: ActivityLevel = ActivityLevel.LOW
    last_drop_at: float | None = None
    last_attempt_at: float | None = None
    last_confirmation_at: float | None = None

    def prune(self, now: float) -> None:
        while self.recent and now - self.recent[0] >= _RECENT_WINDOW:
            self.recent.popleft()
        while self.messages and now - next(iter(self.messages.values()))[0] >= _ACTIVITY_WINDOW:
            _, (_, sender_id) = self.messages.popitem(last=False)
            self.speakers[sender_id] -= 1
            if not self.speakers[sender_id]:
                del self.speakers[sender_id]
        oldest_bucket = floor(now - _ACTIVITY_WINDOW)
        while self.feedback_buckets and next(iter(self.feedback_buckets)) < oldest_bucket:
            _, expired = self.feedback_buckets.popitem(last=False)
            self.feedback_total.subtract(expired)

    def classify(self) -> tuple[ActivityLevel, ActivityLevelReason, ActivityFallback | None]:
        count = len(self.recent)
        if not count:
            return ActivityLevel.LOW, "no_recent_messages", "no_recent_messages"
        if count < _MIN_SAMPLES or self.recent[-1] - self.recent[0] < _MIN_SAMPLE_SPAN:
            return ActivityLevel.LOW, "cold_start", "cold_start"
        if count >= 40:
            return ActivityLevel.HIGH, "high_threshold", None
        if self.level is ActivityLevel.HIGH and count >= 36:
            return ActivityLevel.HIGH, "hysteresis", None
        if count >= 10:
            return ActivityLevel.MEDIUM, "medium_threshold", None
        if self.level is not ActivityLevel.LOW and count >= 8:
            return ActivityLevel.MEDIUM, "hysteresis", None
        return ActivityLevel.LOW, "below_medium_threshold", None


class ActivityMeter:
    """Bounded metadata owned by one event loop, independent of D2 and quota ledgers.

    Human events must already have passed upstream authorization, validation and
    deduplication. This meter also rejects duplicate identities in its retained
    samples. It keeps exact receive-time windows (left-open, right-closed) until
    the sample limit, then declines new samples until space becomes available.

    Feedback is supplied once per reliable business transition. Its one-second
    buckets can include less than one extra second at the old window boundary.
    Per-bucket counts saturate, and the latest send timestamps are kept until
    the group's state expires or is evicted.
    """

    def __init__(
        self, *, clock: Callable[[], float] = monotonic, max_groups: int = 64,
        state_ttl: float = 600.0, max_messages_per_group: int = _MAX_MESSAGES,
    ) -> None:
        if type(max_groups) is not int or not 1 <= max_groups <= 256:
            raise ValueError("Activity group capacity must be between 1 and 256.")
        if type(state_ttl) not in (int, float) or not _ACTIVITY_WINDOW <= state_ttl <= 86400:
            raise ValueError("Activity state TTL must be between 300 and 86400 seconds.")
        if type(max_messages_per_group) is not int or not _MIN_SAMPLES <= max_messages_per_group <= _MAX_MESSAGES:
            raise ValueError("Activity message capacity must be between 3 and 4096.")
        self._clock = clock
        self._max_groups = max_groups
        self._state_ttl = state_ttl
        self._max_messages = max_messages_per_group
        self._groups: OrderedDict[GroupKey, _GroupActivity] = OrderedDict()

    def record_message(
        self, key: GroupKey, *, message_id: int, sender_id: int,
        authorized: bool, valid: bool = True, other_bot: bool = False,
    ) -> bool:
        if (
            authorized is not True or valid is not True or other_bot is not False
            or type(key) is not GroupKey or not _valid_key(key)
            or type(sender_id) is not int or not 0 < sender_id < 2**63 or str(sender_id) == key.bot_id
            or type(message_id) is not int or not -(2**63) <= message_id < 2**63
        ):
            return False
        now = self._clock()
        group = self._writable_group(key, now)
        if message_id in group.messages:
            return False

        self._touch(key, group, now)
        if len(group.messages) == self._max_messages:
            group.last_drop_at = now
            return False

        # Apply decay before the inbound sample so querying snapshots cannot affect hysteresis.
        group.level, _, _ = group.classify()
        group.messages[message_id] = (now, sender_id)
        group.speakers[sender_id] += 1
        group.recent.append(now)
        group.level, _, _ = group.classify()
        return True

    def record_feedback(self, key: GroupKey, outcome: ActivityFeedback, *, authorized: bool) -> bool:
        if (
            authorized is not True or type(outcome) is not ActivityFeedback
            or type(key) is not GroupKey or not _valid_key(key)
        ):
            return False
        now = self._clock()
        group = self._writable_group(key, now)
        second = floor(now)
        bucket = group.feedback_buckets.get(second)
        if bucket is None:
            bucket = group.feedback_buckets[second] = Counter()
        if bucket[outcome] == _MAX_FEEDBACK_PER_BUCKET:
            return False
        bucket[outcome] += 1
        group.feedback_total[outcome] += 1
        if outcome is ActivityFeedback.SEND_ATTEMPT:
            group.last_attempt_at = now
        elif outcome is ActivityFeedback.SEND_CONFIRMED:
            group.last_confirmation_at = now
        self._touch(key, group, now)
        return True

    def snapshot(self, key: GroupKey) -> ActivitySnapshot:
        if type(key) is not GroupKey or not _valid_key(key):
            return ActivitySnapshot()
        now = self._clock()
        self._expire_groups(now)
        group = self._groups.get(key)
        if group is None:
            return ActivitySnapshot()
        group.prune(now)
        level, reason, fallback = group.classify()
        feedback = ActivityFeedbackCounts(**{outcome.value: group.feedback_total[outcome] for outcome in ActivityFeedback})
        interval = group.recent[-1] - group.recent[-2] if len(group.recent) >= 2 else None
        truncated = group.last_drop_at is not None and now - group.last_drop_at < _ACTIVITY_WINDOW
        return ActivitySnapshot(
            level=level, level_reason=reason, fallback_reason=fallback,
            messages_60s=len(group.recent), messages_300s=len(group.messages),
            distinct_speakers_300s=min(len(group.speakers), _MAX_SPEAKERS_REPORTED),
            last_message_interval_seconds=interval, message_window_truncated=truncated,
            feedback_300s=feedback,
            last_send_attempt_at=group.last_attempt_at,
            last_send_confirmed_at=group.last_confirmation_at,
        )

    def prune(self) -> int:
        """Remove idle groups and old samples. Return the number of groups removed."""
        now = self._clock()
        expired = self._expire_groups(now)
        for group in self._groups.values():
            group.prune(now)
        return expired

    def snapshots(self) -> tuple[tuple[GroupKey, ActivitySnapshot], ...]:
        self.prune()
        return tuple((key, self.snapshot(key)) for key in tuple(self._groups))

    def __len__(self) -> int:
        self._expire_groups(self._clock())
        return len(self._groups)

    def _writable_group(self, key: GroupKey, now: float) -> _GroupActivity:
        self._expire_groups(now)
        group = self._groups.get(key)
        if group is None:
            if len(self._groups) == self._max_groups:
                self._groups.popitem(last=False)
            group = self._groups[key] = _GroupActivity(now)
        else:
            group.prune(now)
        return group

    def _touch(self, key: GroupKey, group: _GroupActivity, now: float) -> None:
        group.touched_at = now
        self._groups.move_to_end(key)

    def _expire_groups(self, now: float) -> int:
        before = len(self._groups)
        while self._groups and now - next(iter(self._groups.values())).touched_at >= self._state_ttl:
            self._groups.popitem(last=False)
        return before - len(self._groups)
