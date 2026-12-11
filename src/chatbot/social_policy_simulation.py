"""Compare fixed and experimental participation on synthetic timelines."""

import argparse
import json
from collections import Counter, deque
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from typing import Literal
from weakref import ReferenceType, ref

from .action_gate import ActionGate, ActiveConfig, ConversationActiveConfig
from .continuation import ContinuationCandidate, ContinuationConfig, ContinuationEvent, ContinuationStateManager
from .conversation_decision import ConversationDecision, ConversationDecisionConfig, ConversationDecisionReason
from .group_context import GroupContextConfig, GroupContextManager, GroupContextSnapshot, GroupKey
from .observation_config import ObservationConfig
from .observation_runtime import (
    BudgetReason, CancelReason, EventReason, EventStatus, FinishReason, ObservationCandidate, ObservationEvent,
    ObservationScheduler, _retains_triggers,
)
from .perception import NormalizedMessage
from .social_activity import ActivityFeedback, ActivityMeter, ActivitySnapshot
from .social_decision import DecisionAction, DecisionReason, SocialDecision
from .social_gate import SocialGate, SocialGateConfig
from .social_policy import (
    HourlyLimit, ObservationTiming, ParticipationConfig, ParticipationProfile, PolicyPreview, preview_policy,
)


_HOUR = 3600
_BOT = "9000"
_REPLY = "合成回执正文"
_TARGETS = frozenset({"m1"})


@dataclass(frozen=True, slots=True)
class _Inbound:
    at: float
    group: int = 1
    sender: int = 1
    kind: Literal["message", "explicit_start", "explicit_end", "open_request"] = "message"


@dataclass(frozen=True, slots=True)
class _Scenario:
    events: tuple[_Inbound, ...]
    end_at: float
    scripted_receipts: bool = False


def _bursts(
    count: int, period: float, *, size: int = 3, start: float = 0,
    speakers: int = 3, group: int = 1,
) -> tuple[_Inbound, ...]:
    return tuple(
        _Inbound(start + period * index + 0.3 * offset, group, 1 + (index + offset) % speakers)
        for index in range(count)
        for offset in range(size)
    )


_SCENARIOS = {
    "quiet": _Scenario(tuple(_Inbound(at) for at in (0, 120, 480, 840)), 1500),
    "low_activity": _Scenario(_bursts(12, 25), 320),
    "medium_activity": _Scenario(_bursts(38, 8), 320),
    "high_activity": _Scenario(tuple(_Inbound(index * 0.6, sender=1 + index % 8) for index in range(220)), 155),
    "burst": _Scenario(_bursts(1, 1, size=28) + _bursts(1, 1, size=34, start=72), 130),
    "one_speaker": _Scenario(_bursts(31, 5, speakers=1), 200),
    "multi_group": _Scenario(tuple(
        event for group in range(1, 10) for event in _bursts(12, 24, group=group, speakers=6)
    ), 290),
    "explicit_priority": _Scenario((
        _Inbound(0), _Inbound(0.3), _Inbound(0.6, kind="explicit_start"),
        _Inbound(1), _Inbound(1.4), _Inbound(2), _Inbound(4, kind="explicit_end"),
        *_bursts(1, 1, start=6),
    ), 30),
    "continuation": _Scenario((
        *_bursts(1, 1, speakers=1), _Inbound(2.5), _Inbound(5.5),
        _Inbound(9), _Inbound(400, kind="open_request"),
    ), 430, scripted_receipts=True),
    "quotas": _Scenario(_bursts(45, 22), 1030),
    "threshold_edges": _Scenario((
        *_bursts(30, 8), *_bursts(32, 5, start=310, size=4), *_bursts(18, 20, start=580),
    ), 1500),
}


@dataclass(frozen=True, slots=True)
class _Timer:
    cancel: Callable[[], None]


class _Clock:
    """Use the same deterministic timer order in both replay paths."""

    def __init__(self) -> None:
        self._now = 0.0
        self._next_timer = 0
        self._timers: dict[int, tuple[float, Callable[[], None]]] = {}

    def time(self) -> float:
        return self._now

    def call_at(self, when: float, callback: Callable[[], None], /) -> _Timer:
        self._next_timer += 1
        token = self._next_timer
        self._timers[token] = (when, callback)
        return _Timer(partial(self._timers.pop, token, None))

    def advance(self, now: float) -> None:
        while self._timers:
            token = min(self._timers, key=lambda timer: self._timers[timer][0])
            due, callback = self._timers[token]
            if due > now:
                break
            self._now = due
            del self._timers[token]
            callback()
        self._now = now


class _Ledger:
    """Rolling hour used for the simulated candidate and classification admissions."""

    def __init__(self) -> None:
        self.entries: deque[tuple[float, GroupKey]] = deque()
        self.groups: dict[GroupKey, deque[float]] = {}

    def prune(self, now: float) -> None:
        while self.entries and now - self.entries[0][0] >= _HOUR:
            _, key = self.entries.popleft()
            group = self.groups[key]
            group.popleft()
            if not group:
                del self.groups[key]

    def record(self, key: GroupKey, now: float) -> None:
        self.entries.append((now, key))
        self.groups.setdefault(key, deque()).append(now)

    def rejection(self, key: GroupKey, now: float, limit: HourlyLimit) -> str | None:
        self.prune(now)
        return limit.rejection(len(self.groups.get(key, ())), len(self.entries))


@dataclass(slots=True)
class _Batch:
    started_at: float
    updated_at: float
    timing: ObservationTiming
    messages: dict[int, ReferenceType[NormalizedMessage]] = field(default_factory=dict)
    speakers: set[int] = field(default_factory=set)
    timer: _Timer | None = None


class _AdaptiveObservation:
    """Reference scheduler for the preview. Each batch owns its original timing."""

    def __init__(
        self, clock: _Clock, limit: HourlyLimit, *,
        snapshot: Callable[[GroupKey], GroupContextSnapshot | None],
        on_event: Callable[[ObservationEvent], None],
    ) -> None:
        self._clock = clock
        self._limit = limit
        self._snapshot = snapshot
        self._on_event = on_event
        self._batches: dict[GroupKey, _Batch] = {}
        self._ledger = _Ledger()
        self.batch_timings: dict[str, ObservationTiming] = {}

    def offer(self, key: GroupKey, message: NormalizedMessage, policy: PolicyPreview, *, explicit: bool) -> None:
        if explicit:
            self.cancel(key, "explicit_task")
            self._report("rejected", "explicit_task", key)
            return
        now = self._clock.time()
        batch = self._batches.get(key)
        if batch is None:
            timing = policy.timing
            reason: BudgetReason | Literal["pending_capacity"] | None = self._budget_reason(key, timing)
            if reason is None and len(self._batches) >= min(timing.max_pending_groups, timing.max_tracked_groups):
                reason = "pending_capacity"
            if reason is not None:
                self._report("rejected", reason, key)
                return
            batch = self._batches[key] = _Batch(now, now, timing)
            level = policy.activity_level.value if policy.activity_level is not None else "unavailable"
            self.batch_timings[f"{level}.{policy.activity_reason}"] = timing
        status = "merged" if batch.messages else "created"
        batch.updated_at = now
        batch.messages[message.message_id] = ref(message)
        batch.speakers.add(message.sender_id)
        self._report(status, "eligible", key, batch)
        if batch.timer is not None:
            batch.timer.cancel()
        if len(batch.messages) >= batch.timing.max_messages:
            self._finish(key, "capacity")
            return
        due, finish_reason = min(
            (batch.updated_at + batch.timing.state_ttl, "state_expired"),
            (batch.started_at + batch.timing.max_wait_seconds, "deadline"),
            (batch.updated_at + batch.timing.quiet_seconds, "quiet"),
            key=lambda item: item[0],
        )
        batch.timer = self._clock.call_at(due, partial(self._finish, key, finish_reason))

    def cancel(self, key: GroupKey, reason: CancelReason = "explicit_task") -> None:
        if (batch := self._take(key)) is not None:
            self._report("cancelled", reason, key, batch)

    def context_changed(self, key: GroupKey) -> None:
        if (batch := self._batches.get(key)) is not None and self._matching_snapshot(key, batch) is None:
            self.cancel(key, "stale_context")

    def _take(self, key: GroupKey) -> _Batch | None:
        batch = self._batches.pop(key, None)
        if batch is not None and batch.timer is not None:
            batch.timer.cancel()
        return batch

    def _matching_snapshot(self, key: GroupKey, batch: _Batch) -> GroupContextSnapshot | None:
        if (snapshot := self._snapshot(key)) is not None and _retains_triggers(snapshot, batch.messages.items()):
            return snapshot
        return None

    def _budget_reason(self, key: GroupKey, timing: ObservationTiming) -> BudgetReason | None:
        now = self._clock.time()
        self._ledger.prune(now)
        history = self._ledger.groups.get(key)
        if history and now - history[-1] < timing.cooldown_seconds:
            return "cooldown"
        limit = self._limit.rejection(len(history or ()), len(self._ledger.entries))
        if limit is None and not history and len(self._ledger.groups) >= timing.max_tracked_groups:
            return "budget_capacity"
        return limit

    def _finish(self, key: GroupKey, reason: FinishReason | Literal["state_expired"]) -> None:
        if reason == "state_expired":
            self.cancel(key, "state_expired")
            return
        batch = self._take(key)
        if batch is None:
            return
        if len(batch.messages) < batch.timing.min_messages:
            self._report("discarded", "insufficient_messages", key, batch)
        elif (snapshot := self._matching_snapshot(key, batch)) is None:
            self._report("cancelled", "stale_context", key, batch)
        elif (limited := self._budget_reason(key, batch.timing)) is not None:
            self._report("discarded", limited, key, batch)
        else:
            now = self._clock.time()
            self._ledger.record(key, now)
            candidate = ObservationCandidate(
                f"preview-{snapshot.revision}", key, tuple(batch.messages), snapshot.revision, len(batch.speakers),
                batch.started_at, now, _trigger_refs=tuple(batch.messages.values()),
            )
            self._report("candidate", reason, key, batch, candidate)

    def _report(
        self, status: EventStatus, reason: EventReason, key: GroupKey, batch: _Batch | None = None,
        candidate: ObservationCandidate | None = None,
    ) -> None:
        self._on_event(ObservationEvent(
            status, reason, key, len(batch.messages) if batch else 0, len(batch.speakers) if batch else 0,
            self._clock.time() - batch.started_at if batch else 0.0, len(self._batches),
            len(self._ledger.groups.get(key, ())), len(self._ledger.entries), len(self._ledger.groups), candidate,
        ))


@dataclass(slots=True)
class _Seconds:
    count: int = 0
    minimum: float = float("inf")
    maximum: float = 0
    total: float = 0

    def add(self, seconds: float) -> None:
        self.count += 1
        self.minimum = min(self.minimum, seconds)
        self.maximum = max(self.maximum, seconds)
        self.total += seconds

    def report(self) -> dict[str, int | float | None]:
        return {
            "count": self.count,
            "min": round(self.minimum, 3) if self.count else None,
            "mean": round(self.total / self.count, 3) if self.count else None,
            "max": round(self.maximum, 3) if self.count else None,
        }


class _Replay:
    def __init__(self, scenario: _Scenario, experiment: ParticipationConfig, *, headroom: bool) -> None:
        self.scenario = scenario
        self.experiment = experiment
        self.clock = _Clock()
        self.activity = ActivityMeter(clock=self.clock.time) if experiment.preview_enabled else None
        self.context = GroupContextManager(GroupContextConfig(enabled=True), clock=self.clock.time)
        self.priority: set[GroupKey] = set()
        self.counts: Counter[str] = Counter()
        self.rejections: Counter[str] = Counter()
        self.peak: Counter[str] = Counter(dict.fromkeys((
            "activity_groups", "pending_groups", "pending_messages", "observation_ledger_entries",
            "classification_ledger_entries", "shared_send_ledger_entries", "continuation_windows",
        ), 0))
        self.observation_finishes: Counter[str] = Counter()
        self.activity_levels: Counter[str] = Counter()
        self.activity_reasons: Counter[str] = Counter()
        self.levels: dict[GroupKey, str] = {}
        self.windows: set[GroupKey] = set()
        self.pending_sizes: dict[GroupKey, int] = {}
        self.last_candidates: dict[GroupKey, float] = {}
        self.last_sends: dict[GroupKey, float] = {}
        self.intervals = _Seconds()
        self.waits = _Seconds()
        self.classification = _Ledger()

        self.groups = frozenset(event.group for event in scenario.events)
        self.observation = ObservationConfig(enabled=True, group_allowlist=self.groups)
        self.conversation = ConversationDecisionConfig(enabled=True, transfer_group_allowlist=self.groups)
        self.active = ActiveConfig(group_allowlist=self.groups)
        self.continuation = ContinuationConfig(
            enabled=True, group_allowlist=self.groups, decision_transfer_group_allowlist=self.groups,
            reply_transfer_group_allowlist=self.groups, active_group_allowlist=self.groups,
        )
        if headroom:
            self.observation = replace(
                self.observation, min_messages=2, quiet_seconds=2, cooldown_seconds=10,
                max_per_group_hour=40, max_global_hour=90,
            )
            self.conversation = replace(self.conversation, max_per_group_hour=36, max_global_hour=80)
            self.active = replace(self.active, cooldown_seconds=30, max_per_group_hour=12, max_global_hour=24)
            self.continuation = replace(self.continuation, cooldown_seconds=2, window_seconds=20)
        self.policy = self._preview()
        limits = self.policy.limits
        continuation = replace(
            self.continuation, window_seconds=limits.continuation_window_seconds,
            cooldown_seconds=limits.continuation_cooldown_seconds, max_age_seconds=limits.continuation_max_age_seconds,
            max_turns=limits.continuation_max_turns, max_evaluations=limits.continuation_max_evaluations,
        )
        active_conversation = ConversationActiveConfig(True, self.groups, self.groups)
        self.action = ActionGate(
            self.active, clock=self.clock.time, conversation_active=active_conversation, continuation=continuation,
        )
        self.legacy = SocialGate(SocialGateConfig(enabled=True, group_allowlist=self.groups), clock=self.clock.time)
        self.followups = ContinuationStateManager(
            continuation, authorized=self._authorized, clock=self.clock.time, on_event=self._window_event,
        )
        if experiment.preview_enabled:
            self.scheduler = _AdaptiveObservation(
                self.clock, limits.candidates, snapshot=self._snapshot, on_event=self._observation_event,
            )
        else:
            self.scheduler = ObservationScheduler(
                self.observation, snapshot=self._snapshot, authorized=self._authorized,
                conflicting=self.priority.__contains__, on_event=self._observation_event, loop=self.clock,
            )

    def _preview(self, activity: ActivitySnapshot | None = None) -> PolicyPreview:
        return preview_policy(
            activity, experiment=self.experiment, observation=self.observation, conversation=self.conversation,
            active=self.active, continuation=self.continuation,
        )

    def _authorized(self, key: GroupKey) -> bool:
        return key.chat_id in self.groups

    def _snapshot(self, key: GroupKey) -> GroupContextSnapshot | None:
        return self.context.snapshot(key, touch=False)

    def _record(self, key: GroupKey, outcome: ActivityFeedback) -> None:
        if self.activity is not None:
            self.activity.record_feedback(key, outcome, authorized=self._authorized(key))

    def _peak(self, name: str, value: int) -> None:
        self.peak[name] = max(self.peak[name], value)

    def _window_event(self, event: ContinuationEvent) -> None:
        if event.kind == "opened":
            self.windows.add(event.key)
            self._peak("continuation_windows", len(self.windows))
        elif event.kind == "closed":
            self.windows.discard(event.key)

    def _observation_event(self, event: ObservationEvent) -> None:
        if event.status in ("created", "merged"):
            self.pending_sizes[event.key] = event.message_count
            self._peak("pending_groups", event.pending_groups)
            self._peak("pending_messages", sum(self.pending_sizes.values()))
        elif event.status != "rejected":
            self.pending_sizes.pop(event.key, None)
        if event.candidate is None:
            if event.status in ("rejected", "discarded", "cancelled"):
                self.rejections[f"observation.{event.reason}"] += 1
                if event.reason == "stale_context":
                    self._record(event.key, ActivityFeedback.SNAPSHOT_INVALIDATED)
            return
        self.counts["observation_candidates"] += 1
        self.observation_finishes[event.reason] += 1
        self._peak("observation_ledger_entries", event.global_used)
        self.waits.add(event.waited_seconds)
        now = self.clock.time()
        if event.key in self.last_candidates:
            self.intervals.add(now - self.last_candidates[event.key])
        self.last_candidates[event.key] = now
        self._record(event.key, ActivityFeedback.CANDIDATE)
        self._participate(event.candidate)

    def _participate(self, candidate: ObservationCandidate) -> None:
        key = candidate.group_key
        continuation = isinstance(candidate, ContinuationCandidate)
        begin = self.action.begin_continuation if continuation else self.action.begin_conversation
        admission = begin(candidate, active=True, authorized=self._authorized(key))
        snapshot = self._snapshot(key)
        if snapshot is None or not candidate.matches(snapshot):
            self.rejections["classification.stale_context"] += 1
            self._record(key, ActivityFeedback.SNAPSHOT_INVALIDATED)
            return
        if admission is None:
            self.rejections["classification.unauthorized"] += 1
            return
        now = self.clock.time()
        limits = self.policy.limits
        if (reason := self.classification.rejection(key, now, limits.classifications)) is not None:
            self.rejections[f"classification.{reason}"] += 1
            return
        self.classification.record(key, now)
        self._peak("classification_ledger_entries", len(self.classification.entries))
        self.counts["classification_slots"] += 1
        self._record(key, ActivityFeedback.CLASSIFICATION)

        decision = ConversationDecision(
            DecisionAction.RESPOND,
            ConversationDecisionReason.CONTINUATION if continuation else ConversationDecisionReason.CASUAL_PARTICIPATION,
            ("m1",), candidate.candidate_type,
        )
        check = partial(
            self.action.evaluate_conversation, admission, decision, trigger_labels=_TARGETS,
            decided_at=now, active=True, authorized=True,
        )
        gate = check()
        cooldown = limits.continuation_cooldown_seconds if continuation else limits.ordinary_cooldown_seconds
        if not gate.allowed:
            self._reject_send(key, gate.reason)
        elif key in self.last_sends and now < self.last_sends[key] + cooldown:
            self._reject_send(key, "target_cooldown")
        elif (soft_limit := limits.sends.rejection(gate.group_used, gate.global_used)) is not None:
            self._reject_send(key, f"target_{soft_limit}")
        else:
            self.counts["generation_slots"] += 1
            self._record(key, ActivityFeedback.GENERATION)
            before_attempt = partial(self.followups.begin_send, candidate) if continuation else None
            send = check(record_attempt=True, before_attempt=before_attempt)
            if send.allowed:
                self._note_send(key, send.global_used)
                self._scripted_receipt(candidate, snapshot)
            else:
                self._reject_send(key, send.reason)

    def _reject_send(self, key: GroupKey, reason: str) -> None:
        self.rejections[f"send.{reason}"] += 1
        if reason in ("cooldown", "target_cooldown"):
            self._record(key, ActivityFeedback.SPEECH_COOLDOWN)
        elif "rate_limited" in reason:
            self._record(key, ActivityFeedback.SEND_BUDGET)

    def _note_send(self, key: GroupKey, used: int) -> None:
        self.last_sends[key] = self.clock.time()
        self.counts["hypothetical_send_attempts"] += 1
        self._peak("shared_send_ledger_entries", used)
        self._record(key, ActivityFeedback.SEND_ATTEMPT)

    def _scripted_receipt(self, candidate: ObservationCandidate, snapshot: GroupContextSnapshot) -> None:
        if not self.scenario.scripted_receipts:
            return
        key = candidate.group_key
        self.counts["scripted_confirmations"] += 1
        message_id = -self.counts["scripted_confirmations"]
        self._record(key, ActivityFeedback.SEND_CONFIRMED)
        if isinstance(candidate, ContinuationCandidate):
            if self.followups.confirm(candidate, message_id, _REPLY):
                self.counts["scripted_continuation_confirmations"] += 1
                self._record(key, ActivityFeedback.CONTINUATION_CONFIRMED)
        else:
            sender = next(message.sender_id for message in snapshot.messages
                          if message.message_id == candidate.trigger_message_ids[0])
            self.followups.open(key, message_id, _REPLY, frozenset({sender}))

    def _open_request(self, key: GroupKey, message: NormalizedMessage, revision: int) -> None:
        self.scheduler.cancel(key, "open_request")
        self.followups.cancel(key, "open_request")
        result = self.legacy.evaluate(
            message, locally_authorized=self._authorized(key), context_revision=revision,
            pending_task=key in self.priority,
        )
        if result.candidate is None:
            self.rejections[f"legacy.{result.reason}"] += 1
            return
        self.counts["legacy_candidates"] += 1
        self._record(key, ActivityFeedback.CANDIDATE)
        self.counts["classification_slots"] += 1
        self._record(key, ActivityFeedback.CLASSIFICATION)
        decision = SocialDecision(DecisionAction.RESPOND, DecisionReason.UNANSWERED)
        check = partial(self.action.evaluate, result.candidate, decision, active=True, authorized=True)
        gate = check()
        if not gate.allowed:
            self._reject_send(key, gate.reason)
            return
        self.counts["generation_slots"] += 1
        self._record(key, ActivityFeedback.GENERATION)
        send = check(record_attempt=True)
        if send.allowed:
            self._note_send(key, send.global_used)
        else:
            self._reject_send(key, send.reason)

    def _ingest(self, event: _Inbound, identity: int) -> None:
        key = GroupKey("qq", _BOT, event.group)
        if event.kind == "explicit_start":
            self.priority.add(key)
            self.scheduler.cancel(key, "explicit_task")
            self.followups.cancel(key, "explicit_task")
            return
        if event.kind == "explicit_end":
            self.priority.discard(key)
            return
        message = NormalizedMessage(
            key.platform, key.bot_id, "group", key.chat_id, event.sender, identity,
            "有没有人知道图书馆什么时候关门" if event.kind == "open_request" else "合成讨论消息",
            (), None, ("text",), int(event.at),
        )
        if not self._authorized(key) or not self.context.append(message) or (snapshot := self._snapshot(key)) is None:
            return
        self.scheduler.context_changed(key)
        policy = self.policy
        if self.activity is not None:
            self.activity.record_message(key, message_id=identity, sender_id=event.sender, authorized=True)
            self._peak("activity_groups", len(self.activity))
            policy = self._preview(self.activity.snapshot(key))
            level = policy.activity_level.value if policy.activity_level is not None else "unavailable"
            self.activity_levels[level] += 1
            if self.levels.get(key, level) != level:
                self.counts["activity_switches"] += 1
            self.levels[key] = level
            self.activity_reasons[policy.activity_reason] += 1
        if event.kind == "open_request":
            self._open_request(key, message, snapshot.revision)
            return
        explicit = key in self.priority
        if not explicit:
            candidate, consumed = self.followups.offer(message, snapshot)
            if candidate is not None:
                self.counts["continuation_candidates"] += 1
                self._record(key, ActivityFeedback.CANDIDATE)
                self._record(key, ActivityFeedback.CONTINUATION_EVALUATION)
                self._participate(candidate)
                self.followups.finish(candidate)
            if consumed:
                return
        if isinstance(self.scheduler, _AdaptiveObservation):
            self.scheduler.offer(key, message, policy, explicit=explicit)
        else:
            self.scheduler.offer(message, revision=snapshot.revision, explicit_pending=explicit)

    def run(self) -> dict[str, object]:
        for identity, event in enumerate(sorted(self.scenario.events, key=lambda event: event.at), 1):
            self.clock.advance(event.at)
            self._ingest(event, identity)
        self.clock.advance(self.scenario.end_at)
        self.followups.prune()
        if self.activity is not None:
            self.activity.prune()
        return {
            "observation_candidates": self.counts["observation_candidates"],
            "continuation_candidates": self.counts["continuation_candidates"],
            "legacy_candidates": self.counts["legacy_candidates"],
            "observation_interval_seconds": self.intervals.report(),
            "batch_wait_seconds": self.waits.report(),
            "observation_finish_reasons": dict(self.observation_finishes),
            "rejections": dict(self.rejections),
            "classification_slots": self.counts["classification_slots"],
            "generation_slots": self.counts["generation_slots"],
            "model_call_upper_bound_for_replayed_candidates": self.counts["classification_slots"] * 2,
            "hypothetical_send_attempts": self.counts["hypothetical_send_attempts"],
            "scripted_confirmations": self.counts["scripted_confirmations"],
            "scripted_continuation_confirmations": self.counts["scripted_continuation_confirmations"],
            "activity_reads_by_level": dict(self.activity_levels),
            "activity_reasons": dict(self.activity_reasons),
            "activity_switches": self.counts["activity_switches"],
            "preview_batch_timings": {
                label: asdict(timing) for label, timing in self.scheduler.batch_timings.items()
            } if isinstance(self.scheduler, _AdaptiveObservation) else {},
            "peak_state": dict(self.peak),
            "activity_groups_at_end": len(self.activity) if self.activity is not None else 0,
        }


def compare_scenarios(
    profile: ParticipationProfile = ParticipationProfile.CONSERVATIVE, *,
    preset: Literal["defaults", "headroom"] = "defaults", scenario: str | None = None,
) -> dict[str, object]:
    """Compare the same synthetic events and hard settings without reading local configuration."""
    if preset not in ("defaults", "headroom"):
        raise ValueError("Unknown synthetic settings preset")
    selected = _SCENARIOS if scenario is None else {scenario: _SCENARIOS[scenario]}
    fixed = ParticipationConfig()
    experiment = ParticipationConfig(preview_enabled=True, profile=profile)
    policies = {}
    scenarios = {}
    for name, timeline in selected.items():
        comparison = {"inbound_events": len(timeline.events)}
        for label, config in (("fixed", fixed), ("preview", experiment)):
            replay = _Replay(timeline, config, headroom=preset == "headroom")
            if label not in policies:
                policies[label] = asdict(replay.policy)
            comparison[label] = replay.run()
        scenarios[name] = comparison
    return {
        "data_source": "synthetic",
        "runtime_effective": False,
        "preset": preset,
        "preview_profile": profile.value,
        "assumptions": {
            "immediate_stages": True,
            "assume_respond_for_resource_accounting": True,
            "receipts_only_in_scripted_scenario": True,
            "actual_model_requests": 0,
            "actual_qq_sends": 0,
        },
        "policies_at_start": policies,
        "scenarios": scenarios,
    }


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=list(ParticipationProfile), default=ParticipationProfile.CONSERVATIVE)
    parser.add_argument("--preset", choices=("defaults", "headroom"), default="defaults")
    parser.add_argument("--scenario", choices=_SCENARIOS)
    args = parser.parse_args(argv)
    report = compare_scenarios(ParticipationProfile(args.profile), preset=args.preset, scenario=args.scenario)
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
